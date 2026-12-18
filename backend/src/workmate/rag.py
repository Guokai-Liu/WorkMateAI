"""Opt-in one-document knowledge runs. No prompt history, vector cache or draft events."""

import asyncio
import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from hashlib import sha256

import httpx2
from openai import OpenAIError
from sqlalchemy import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from . import evidence, knowledge, rag_wire, retrieval, telemetry
from .db import transaction
from .indexing import checksum
from .provider import Failure
from .rag_wire import MODEL, RagConfig, Vector, require
from .store import Problem, digest, emit, row, sql

NAMES = {"simulation": "BailianRagMock", "live": "BailianRag"}
# Only the reviewed fictional seed may leave the process. Titles/metadata never do.
APPROVED = "184ef7e1796ce1ad1021474ce9952e1f46df62150fc37ea51c9e8257d58638c2"


def project_mode(item: dict, name: str) -> None:
    for mode, provider in NAMES.items():
        if name == provider:
            item["rag_mode"] = mode


def pin(db: Connection, cfg: RagConfig, session_hash: str, owner: str, question: str) -> str:
    tick = sql(db, "SELECT tick FROM visibility_clock").scalar_one()
    return checksum([cfg.scope, session_hash, owner, question, tick])


def admission(
    db: Connection, cfg: RagConfig | None, body: dict, owner: str, session_hash: str
) -> tuple:
    if not cfg or body.get("rag_scope") != cfg.scope or not session_hash:
        raise Problem(409, "RAG_CHANGED")
    text = body["text"]
    if (
        len(text.encode()) > 256
        or not re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9，,。?？ ]+", text)
        or re.search("[0-9]{4}", text)
        or retrieval.topic(text) != "device"
        or evidence.asks_calendar(text)
    ):
        raise Problem(422, "RAG_UNSUPPORTED")
    if cfg.mode == "live" and (
        owner != cfg.employee
        or digest(text) != cfg.query_sha256
        or time.time() >= cfg.expires
        or row(db, "SELECT 1 FROM agent_run WHERE provider_name=?", NAMES["live"])
    ):
        raise Problem(409, "RAG_CLOSED")
    return "mock", NAMES[cfg.mode], MODEL, pin(db, cfg, session_hash, owner, text)


@dataclass(frozen=True)
class Source:
    owner: str
    question: str
    manifest: str
    hits: tuple[retrieval.Hit, ...]


def read(db: Connection, rid: str, cfg: RagConfig, *, completed: bool = False) -> Source:
    task = knowledge.question(db, rid)
    require(
        task
        and task["status"] == ("completed" if completed else "running")
        and task["provider_mode"] == "mock"
    )
    owner, text = task["owner_id"], task["text"]
    saved = row(db, "SELECT provider_name,config_id,model_alias FROM agent_run WHERE id=?", rid)
    require(saved["provider_name"] == NAMES[cfg.mode] and saved["model_alias"] == MODEL)
    allowed = retrieval.allowed(db, owner)
    require(len(allowed) == 1 and allowed[0]["raw_sha256"] == APPROVED)
    src = allowed[0]
    chunks = retrieval.passages(db, src)
    raw = sql(
        db, "SELECT content FROM document_original WHERE version_id=?", src["id"]
    ).scalar_one()
    require(sha256(raw).hexdigest() == APPROVED and len(chunks) == 4)
    hits = []
    for i, c in enumerate(chunks, 1):
        require(
            c["ordinal"] == i
            and digest(c["text"]) == c["text_sha256"]
            and raw[c["byte_start"] : c["byte_end"]].decode() == c["text"]
        )
        hits.append(
            retrieval.Hit(
                src["id"],
                src["generation"],
                c["id"],
                i,
                c["text"],
                tuple(json.loads(c["headings"])),
                0.0,
            )
        )
    require(evidence.sections(retrieval.Selection("ok", "device", tuple(hits), len(hits))))
    if cfg.mode == "live":
        require(
            owner == cfg.employee
            and src["id"] == cfg.version
            and digest(text) == cfg.query_sha256
            and time.time() < cfg.expires
        )
    require(
        any(
            pin(db, cfg, h, owner, text) == saved["config_id"]
            for h in sql(
                db,
                "SELECT token_hash FROM session WHERE employee_id=? AND expires>?",
                owner,
                time.time(),
            ).scalars()
        )
    )
    require(retrieval.allowed(db, owner) == allowed)
    return Source(owner, text, src["manifest"], tuple(hits))


def rank(source: Source, vectors: tuple[Vector, ...], query: Vector) -> retrieval.Selection:
    scores = sorted(
        (
            replace(hit, score=math.sumprod(v, query))
            for hit, v in zip(source.hits, vectors, strict=True)
        ),
        key=lambda h: (-h.score, h.ordinal),
    )
    if scores[0].score < 0.15:
        raise Failure("rag_low")
    top = {h.ordinal for h in scores[: retrieval.TOP_K]}
    hits = tuple(
        replace(h, neighbor=h.ordinal not in top)
        for h in scores
        if any(abs(h.ordinal - k) <= 1 for k in top)
    )
    require(sum(len(h.text.encode()) + 64 for h in hits) <= retrieval.BUDGET)
    return retrieval.Selection("ok", "device", hits, len(source.hits))


def payload(selection: retrieval.Selection, question: str) -> dict[str, retrieval.Hit]:
    sections = evidence.sections(selection)
    require(sections)
    return {
        checksum([question, h.vid, h.generation, h.chunk_id, digest(h.text)]): h
        for h, _ in sections
    }


def bind_input(source: Source, step: int, body: dict) -> None:
    """Compare the wire payload to the authorized bytes, independently of SDK arguments."""
    if step < 3:
        expected = [h.text for h in source.hits] if step == 1 else [source.question]
        require(body["input"] == expected)
        return
    anchors = [
        {
            "ref": checksum([source.question, h.vid, h.generation, h.chunk_id, digest(h.text)]),
            "text": h.text,
        }
        for h in source.hits[1:3]
    ]
    prompt = {"instruction": rag_wire.INSTRUCTION, "question": source.question, "evidence": anchors}
    require(body["messages"][1]["content"] == json.dumps(prompt, ensure_ascii=False))


def validate(
    candidate: object, lookup: dict, selection: retrieval.Selection, question: str
) -> tuple[str, tuple]:
    require(isinstance(candidate, list) and len(candidate) == 4)
    claims = []
    for item in candidate:
        require(
            isinstance(item, dict)
            and set(item) == {"ref", "quote"}
            and isinstance(item["ref"], str)
            and item["ref"] in lookup
            and isinstance(item["quote"], str)
            and item["quote"]
        )
        hit = lookup[item["ref"]]
        require(item["quote"] in hit.text)
        claims.append(evidence.paragraph(hit, item["quote"]))
    reason, text = evidence.verify(selection, tuple(claims), question=question)
    require(reason == "ok")
    return text, tuple(claims)


async def answer(
    engine: Engine, rid: str, cfg: RagConfig, signal: asyncio.Event, finish: Callable
) -> None:
    deadline = time.monotonic() + 60

    def active() -> None:
        require(not signal.is_set() and time.monotonic() < deadline)

    def prepare() -> Source:
        with transaction(engine, True) as db:
            source = read(db, rid, cfg)
            emit(db, rid, "knowledge.checking")
            return source

    def guard(step: int, reserve: bool) -> None:
        # Commit the debit before dispatch. Even an interrupted handoff consumes the step.
        with transaction(engine, True) as db:
            require(read(db, rid, cfg) == source)
            require(1 <= step <= 3 and sum(rag_wire.HOLDS[:step]) <= rag_wire.LIMIT)
            if reserve:
                require(
                    sql(
                        db,
                        "UPDATE agent_run SET attempts=? WHERE id=? AND attempts=? AND status='running'",
                        step,
                        rid,
                        step - 1,
                    ).rowcount
                    == 1
                )
            else:
                require(
                    sql(db, "SELECT attempts FROM agent_run WHERE id=?", rid).scalar_one() == step
                )
            active()

    async def check(step: int, reserve: bool = False, body: dict | None = None) -> None:
        if reserve:
            require(body is not None)
            bind_input(source, step, body)
        await asyncio.to_thread(guard, step, reserve)
        active()

    def commit(candidate: object) -> None:
        with transaction(engine, True) as db:
            require(
                read(db, rid, cfg) == source
                and sql(db, "SELECT attempts FROM agent_run WHERE id=?", rid).scalar_one() == 3
            )
            began = time.monotonic()
            try:
                text, claims = validate(candidate, lookup, selection, source.question)
            except Failure, ValueError, TypeError, LookupError:
                telemetry.observed("verification", began, "rag_rejected")
                raise
            telemetry.observed("verification", began, "ok")
            require(read(db, rid, cfg) == source)
            active()
            require(finish(db, rid, "stop", verified=text))
            knowledge.store_result(db, rid, "ok", text, claims)
            require(read(db, rid, cfg, completed=True) == source)
            active()

    try:
        async with asyncio.timeout(60):
            source = await asyncio.to_thread(prepare)
            docs = await telemetry.measured(
                "embedding_documents",
                rag_wire.encode(cfg, 1, [hit.text for hit in source.hits], check),
            )
            await check(1)
            (query,) = await telemetry.measured(
                "embedding_question", rag_wire.encode(cfg, 2, [source.question], check)
            )
            await check(2)
            started = time.monotonic()
            try:
                selection = rank(source, docs, query)
                lookup = payload(selection, source.question)
            except Failure as exc:
                telemetry.observed("retrieval", started, exc.reason)
                raise
            telemetry.observed("retrieval", started, selection.reason)
            blocks = [{"ref": key, "text": h.text} for key, h in lookup.items()]
            candidate = await telemetry.measured(
                "generation", rag_wire.propose(cfg, source.question, blocks, check, signal)
            )
            await asyncio.to_thread(commit, candidate)
    except SQLAlchemyError, TimeoutError:
        raise
    except Failure as exc:
        raise Failure("rag_low" if exc.reason == "rag_low" else "rag_rejected") from None
    except (
        OpenAIError,
        httpx2.HTTPError,
        httpx2.InvalidURL,
        Problem,
        OSError,
        RuntimeError,
        LookupError,
        TypeError,
        ValueError,
        AttributeError,
        ArithmeticError,
    ):
        # Provider exceptions can contain URLs or request bodies. Never pass them to events.
        raise Failure("rag_rejected") from None
