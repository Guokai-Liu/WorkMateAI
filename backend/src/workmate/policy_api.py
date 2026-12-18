"""Opt-in employee workflow. No business writes or public tool executor."""

import asyncio
import json
import time
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from . import policy_rules as rules
from .api import BASE, Body, Key, token
from .db import visible_read
from .policy_flow import Flow
from .provider import MockProvider
from .retrieval import allowed, passages
from .store import Problem, actor, digest, owned, row, uid

TTL = 600
LIMIT = 32
ROOT = BASE + "/conversations/{cid}/policy-runs"
TEXT_BYTES = 8192
TEXT_CHUNKS = 4
STRUCTURED_BYTES = 8192
STRUCTURED_CHUNKS = 16
COORDINATES = ("start", "end", "source_start", "source_end", "byte_start", "byte_end")


class Start(Body):
    mode: Literal["standard", "review"]


class Decision(Body):
    decision: Literal["accept", "abandon"]


@dataclass(frozen=True)
class Owner:
    session: str
    employee: str
    conversation: str


@dataclass
class Job:
    owner: Owner
    key: str
    deadline: float
    flow: Flow
    answer: tuple[str, str] | None = None
    task: asyncio.Task | None = None


@dataclass
class Pending:
    owner: Owner
    guided: bool
    future: asyncio.Future


def require(ok: bool):
    if not ok:
        raise Problem(404, "NOT_FOUND")


def identity(engine, req: Request, cid: str) -> Owner:
    csrf = req.headers.get("x-csrf-token", "") if req.method == "POST" else None
    if (
        len(req.headers.getlist("x-csrf-token")) > 1
        or len(req.headers.getlist("idempotency-key")) > 1
    ):
        raise Problem(422, "INVALID_INPUT")
    with visible_read(engine) as db:
        who = actor(db, token(req), csrf)
        if who["role"] != "employee":
            raise Problem(403, "FORBIDDEN")
        owned(db, cid, who["user_ref"])
    return Owner(digest(token(req)), who["user_ref"], cid)


def _parsed_chunks(chunks: list[dict], parsed: list[dict], text: str, count: int) -> None:
    require(isinstance(parsed, list) and len(chunks) == len(parsed) == count)
    for chunk, item in zip(chunks, parsed, strict=True):
        require(isinstance(item, dict))
        span = item.get("span")
        require(isinstance(span, dict))
        require(chunk["ordinal"] == item["ordinal"])
        require(json.loads(chunk["headings"]) == item["headings"])
        require(
            chunk["first_paragraph"] == item["first_paragraph"]
            and chunk["last_paragraph"] == item["last_paragraph"]
        )
        start, end = span.get("start"), span.get("end")
        require(type(start) is int and type(end) is int and 0 <= start < end <= len(text))
        require(chunk["text"] == item["text"] == text[start:end])
        require(digest(chunk["text"]) == chunk["text_sha256"] == item["text_sha256"])
        require(all(chunk[key] == span[key] for key in COORDINATES))


def _cached_chunks(chunks: list[dict], source: rules.Source, count: int) -> None:
    require(len(chunks) == len(source.spans) == count)
    for chunk, (left, right) in zip(chunks, source.spans, strict=True):
        require(0 <= left < right <= len(source.text))
        require(chunk["start"] == left and chunk["end"] == right)
        require(chunk["text"] == source.text[left:right])
        require(digest(chunk["text"]) == chunk["text_sha256"])


def _policy_blocks(parsed: dict, text: str, fmt: str) -> tuple[rules.Block, ...]:
    items = parsed.get("blocks")
    require(isinstance(items, list) and bool(items))
    blocks = []
    previous = 0
    for item in items:
        require(isinstance(item, dict))
        kind, level, span, location = (
            item.get("kind"),
            item.get("level"),
            item.get("span"),
            item.get("location"),
        )
        require(kind in ("heading", "paragraph", "table_cell"))
        require(type(level) is int and 0 <= level <= 6)
        require(isinstance(span, dict) and isinstance(location, dict))
        start, end = span.get("start"), span.get("end")
        require(type(start) is int and type(end) is int and previous <= start < end <= len(text))
        previous = end
        require(location.get("format") == fmt)
        if fmt == "pdf":
            require(type(location.get("page")) is int and location["page"] >= 1)
        elif "table" in location:
            require(
                all(
                    type(location.get(key)) is int and location[key] >= 1
                    for key in ("table", "row", "column")
                )
            )
        else:
            require(type(location.get("paragraph")) is int and location["paragraph"] >= 1)
        blocks.append(rules.Block(kind, level, start, end, text[start:end], dict(location)))
    return tuple(blocks)


def material(engine, who: Owner, cached: rules.Source | None = None) -> rules.Source:
    with visible_read(engine) as db:

        def current():
            require(
                bool(
                    row(
                        db,
                        "SELECT 1 FROM session WHERE token_hash=? AND employee_id=? AND expires>?",
                        who.session,
                        who.employee,
                        time.time(),
                    )
                )
            )
            owned(db, who.conversation, who.employee)
            choices = [
                v
                for v in allowed(db, who.employee)
                if row(
                    db,
                    "SELECT 1 FROM document d WHERE d.active_version_id=? AND d.category='policy'",
                    v["id"],
                )
            ]
            require(len(choices) == 1)
            return choices[0]

        src = current()
        version = row(
            db,
            """SELECT revision,byte_count,chunk_count,format,filename,rule
               FROM document_version WHERE id=?""",
            src["id"],
        )
        require(version is not None)
        fmt = version["format"]
        require(fmt in ("md", "txt", "pdf", "docx"))
        chunks = passages(db, src)
        raw = row(db, "SELECT content FROM document_original WHERE version_id=?", src["id"])
        require(bool(raw))
        require(len(raw["content"]) == version["byte_count"])
        require(sha256(raw["content"]).hexdigest() == src["raw_sha256"])

        if fmt in ("md", "txt"):
            require(version["byte_count"] <= TEXT_BYTES and version["chunk_count"] == TEXT_CHUNKS)
            require(len(chunks) == TEXT_CHUNKS)
            text = raw["content"].decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
            spans = tuple((c["start"], c["end"]) for c in chunks)
            require(
                all(
                    0 <= a < b <= len(text)
                    and text[a:b] == c["text"]
                    and digest(c["text"]) == c["text_sha256"]
                    for c, (a, b) in zip(chunks, spans, strict=True)
                )
            )
            require(current() == src)
            return rules.Source(
                src["id"],
                version["revision"],
                src["generation"],
                src["raw_sha256"],
                src["manifest"],
                text,
                spans,
                format=fmt,
            )

        require(version["filename"].rsplit(".", 1)[-1].lower() == fmt)
        require(version["chunk_count"] <= STRUCTURED_CHUNKS)
        require(len(chunks) == version["chunk_count"])
        if cached is not None:
            require(
                cached.version == src["id"]
                and cached.revision == version["revision"]
                and cached.generation == src["generation"]
                and cached.sha == src["raw_sha256"]
                and cached.manifest == src["manifest"]
                and cached.format == fmt
            )
            _cached_chunks(chunks, cached, version["chunk_count"])
            require(current() == src)
            return cached

        from .document_api import parse as parse_original

        parsed = parse_original(version["filename"], raw["content"])
        require(parsed.get("rule") == version["rule"])
        text = parsed.get("text")
        require(type(text) is str and len(text.encode()) <= STRUCTURED_BYTES)
        _parsed_chunks(chunks, parsed.get("chunks", []), text, version["chunk_count"])
        blocks = _policy_blocks(parsed, text, fmt)
        spans = tuple((c["start"], c["end"]) for c in chunks)
        require(current() == src)
        return rules.Source(
            src["id"],
            version["revision"],
            src["generation"],
            src["raw_sha256"],
            src["manifest"],
            text,
            spans,
            format=fmt,
            blocks=blocks,
        )


def install_policy(app: FastAPI) -> None:
    if (
        hasattr(app.state, "policy_jobs")
        or type(app.state.runner.provider) is not MockProvider
        or app.state.runner.rag is not None
    ):
        raise ValueError("offline only")
    engine = app.state.engine
    jobs: dict[str, Job] = {}
    app.state.policy_jobs = jobs
    retired: set[str] = set()
    pending_starts: dict[tuple[str, str], Pending] = {}

    def expire(rid: str):
        job = jobs.pop(rid, None)
        if job and job.task and not job.task.done():
            job.task.cancel()

    def lookup(req: Request, cid: str, rid: str) -> Job:
        who = identity(engine, req, cid)
        job = jobs.get(rid)
        if not job or job.owner != who or time.monotonic() >= job.deadline:
            raise Problem(404, "NOT_FOUND")
        job.flow.read()
        return job

    @app.post(ROOT, status_code=202)
    async def begin(req: Request, cid: str, body: Start, key: Key):
        who = await run_in_threadpool(identity, engine, req, cid)
        guided = body.mode == "review"
        for rid, job in list(jobs.items()):
            if time.monotonic() >= job.deadline:
                expire(rid)
            elif job.owner.session == who.session and job.key == key:
                if who != job.owner or guided != job.flow.guided:
                    raise Problem(409, "KEY_CONFLICT")
                await run_in_threadpool(job.flow.read)
                return {"id": rid}
        marker = digest(who.session + ":" + key)
        pending_key = (who.session, key)
        pending = pending_starts.get(pending_key)
        if pending is not None:
            if who != pending.owner or guided != pending.guided:
                raise Problem(409, "KEY_CONFLICT")
            result, error = await asyncio.shield(pending.future)
            if error is not None:
                raise error
            return {"id": result}
        if marker in retired:
            raise Problem(409, "TASK_CLOSED")
        if len(jobs) + len(pending_starts) >= LIMIT or len(retired) + len(pending_starts) >= 1024:
            raise Problem(429, "LIMIT")
        pending = Pending(who, guided, asyncio.get_running_loop().create_future())
        pending_starts[pending_key] = pending
        try:
            source = await run_in_threadpool(material, engine, who)
            rid = uid()
            deadline = time.monotonic() + TTL

            def recheck():
                require(material(engine, who, source) == source and time.monotonic() < deadline)
                return source

            flow = Flow(rid, recheck, guided)
            task = asyncio.create_task(flow.drive())
        except BaseException as exc:
            pending_starts.pop(pending_key, None)
            if not pending.future.done():
                pending.future.set_result(
                    (None, exc if isinstance(exc, Exception) else Problem(503, "START_CANCELLED"))
                )
            raise
        retired.add(marker)
        jobs[rid] = Job(who, key, deadline, flow, task=task)
        asyncio.get_running_loop().call_later(TTL, expire, rid)
        pending_starts.pop(pending_key, None)
        if not pending.future.done():
            pending.future.set_result((rid, None))
        return {"id": rid}

    def verified(job: Job):
        flow = job.flow
        if flow.status not in ("completed", "paused") or not flow.candidate:
            raise Problem(409, "NOT_READY")
        source = flow.read()
        facts = rules.verify(source, flow.candidate)
        flow.read()
        return source, facts

    @app.post(ROOT + "/{rid}/resume", status_code=202)
    async def resume(req: Request, cid: str, rid: str, body: Decision, key: Key):
        job = lookup(req, cid, rid)
        answer = (key, body.decision)
        if job.answer == answer:
            return {"id": rid}
        if job.answer or job.flow.status != "paused" or key == job.key:
            raise Problem(409, "TASK_CLOSED")
        verified(job)
        job.answer = answer
        job.flow.status = "running"
        job.task = asyncio.create_task(job.flow.drive(body.decision))
        return {"id": rid}

    @app.get(ROOT + "/{rid}")
    async def snapshot(req: Request, cid: str, rid: str):
        job = lookup(req, cid, rid)
        result = {"id": rid, "status": job.flow.status, "calls": job.flow.calls, "usage": None}
        if job.flow.status in ("completed", "paused"):
            source, facts = verified(job)
            result.update(
                revision=source.revision,
                sha=source.sha,
                facts=facts,
                format=source.format,
            )
        return result

    @app.get(ROOT + "/{rid}/source/{ordinal}")
    async def locate(req: Request, cid: str, rid: str, ordinal: int):
        source, facts = verified(lookup(req, cid, rid))
        require(0 <= ordinal < len(facts))
        fact = facts[ordinal]
        left, right = source.spans[fact["ordinal"] - 1]
        return {
            "before": source.text[left : fact["start"]],
            "quote": fact["quote"],
            "after": source.text[fact["end"] : right],
            "format": source.format,
            "normalized": {"start": fact["start"], "end": fact["end"]},
            "location": fact.get("location"),
        }

    @app.get(ROOT + "/{rid}/events")
    async def events(req: Request, cid: str, rid: str):
        job = lookup(req, cid, rid)
        last = req.headers.get("last-event-id", "0")
        if (
            not last.isascii()
            or not last.isdecimal()
            or len(last) > 3
            or int(last) > len(job.flow.trace)
        ):
            raise Problem(422, "INVALID_INPUT")

        async def stream():
            cursor = int(last)
            while True:
                try:
                    lookup(req, cid, rid)
                except Problem:
                    return
                flow = job.flow
                while cursor < len(flow.trace):
                    event = flow.trace[cursor]
                    cursor += 1
                    yield f"id: {cursor}\ndata: {json.dumps(event)}\n\n"
                if flow.status != "running":
                    yield f"event: settled\ndata: {json.dumps({'status': flow.status})}\n\n"
                    return
                await asyncio.sleep(0.04)

        return StreamingResponse(stream(), media_type="text/event-stream")
