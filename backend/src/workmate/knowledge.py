"""Private offline drafts. Only verified text is committed, never streamed."""

import asyncio
import json
import time
from collections.abc import Callable
from hashlib import sha256

from sqlalchemy import Connection, Engine

from . import evidence, hybrid_contract, retrieval
from .db import transaction
from .indexing import checksum
from .provider import Failure
from .store import Problem, emit, row, sql, uid


def question(db: Connection, rid: str):
    return row(
        db,
        """SELECT c.owner_id,m.text,r.status,r.provider_mode FROM agent_run r
             JOIN conversation c ON c.id=r.conversation_id JOIN message m
             ON m.id=r.input_message_id AND m.conversation_id=c.id AND m.role='user'
             WHERE r.id=? AND r.channel='knowledge'""",
        rid,
    )


def route(engine: Engine, rid: str) -> tuple[str, str]:
    with transaction(engine) as db:
        return tuple(sql(db, "SELECT channel,provider_name FROM agent_run WHERE id=?", rid).one())


def store_result(
    db: Connection, rid: str, reason: str, text: str, claims: tuple[evidence.Claim, ...]
) -> None:
    mid = sql(
        db, "SELECT output_message_id FROM agent_run WHERE id=? AND status='completed'", rid
    ).scalar_one()
    anchors = []
    for n, claim in enumerate(claims, 1):
        chunk = row(
            db,
            "SELECT ordinal,text_sha256 FROM chunk WHERE version_id=? AND id=?",
            claim.version_id,
            claim.chunk_id,
        )
        anchors.append(
            [
                uid(),
                mid,
                n,
                claim.version_id,
                claim.generation,
                claim.chunk_id,
                chunk["ordinal"],
                claim.start,
                claim.start + len(claim.quote),
                chunk["text_sha256"],
            ]
        )
    seal = checksum([mid, rid, reason, text, anchors])
    inserted = sql(
        db, "INSERT INTO knowledge_result VALUES(?,?,?,?,?)", mid, rid, reason, len(anchors), seal
    )
    if inserted.rowcount != 1:
        raise RuntimeError("incomplete knowledge result")
    for anchor in anchors:
        if sql(db, "INSERT INTO citation VALUES(?,?,?,?,?,?,?,?,?,?)", *anchor).rowcount != 1:
            raise RuntimeError("incomplete citation")
    if anchors and not row(
        db, "SELECT 1 FROM answer_origin WHERE message_id=? AND version_id=?", mid, anchors[0][3]
    ):
        raise RuntimeError("missing dependency")
    if not row(db, "SELECT 1 FROM run_event WHERE run_id=? AND kind='run.completed'", rid):
        raise RuntimeError("missing terminal")


def commit(
    engine: Engine,
    rid: str,
    owner: str,
    query: str,
    selection: retrieval.Selection,
    draft: tuple[evidence.Claim, ...],
    finish: Callable,
    deadline: float,
    *,
    select: Callable | None = None,
    verify: Callable | None = None,
) -> None:
    with transaction(engine, True) as db:
        task = question(db, rid)
        if not task or task["status"] != "running":
            return
        if task["owner_id"] != owner or task["text"] != query or task["provider_mode"] != "mock":
            raise RuntimeError("wrong task")
        # Recompute against the locked, current view, including potentially conflicting sources.
        sources = []
        if selection.reason == "ok":
            sources = retrieval.allowed(db, owner)
            current = (select or retrieval.select)(db, sources, query)
            if current != selection or sources != retrieval.allowed(db, owner):
                selection = retrieval.Selection("no_evidence", selection.topic)
        from . import telemetry

        started = time.monotonic()
        if verify is None:
            reason, text = evidence.verify(
                selection, draft, question=task["text"], include_calendar=True
            )
        else:
            reason, text = verify(db, selection, draft, question=task["text"])
        telemetry.observed("verification", started, reason)
        if reason == "ok" and sources != retrieval.allowed(db, owner):
            reason = "no_evidence"
            text = evidence.REFUSALS[reason]
        if finish(db, rid, "stop", verified=text):
            store_result(db, rid, reason, text, draft if reason == "ok" else ())
            if time.monotonic() >= deadline:
                raise Failure("timeout")
            if reason == "ok" and sources != retrieval.allowed(db, owner):
                raise Failure("unavailable")


def prepare(engine: Engine, rid: str):
    with transaction(engine, True) as db:
        task = question(db, rid)
        if not task or task["status"] != "running":
            return None
        if task["provider_mode"] != "mock":
            raise RuntimeError("offline only")
        emit(db, rid, "knowledge.checking")
    return task["owner_id"], task["text"]


async def answer(
    engine: Engine, rid: str, signal: asyncio.Event, finish: Callable, timeout: float
) -> None:
    deadline = time.monotonic() + timeout
    task = await asyncio.to_thread(prepare, engine, rid)
    if not task:
        return
    owner, query = task
    from . import telemetry

    selection = await telemetry.measured(
        "retrieval", asyncio.to_thread(retrieval.retrieve, engine, owner, query)
    )
    if signal.is_set():
        return
    draft = (
        await asyncio.to_thread(evidence.propose, selection, query)
        if selection.reason == "ok"
        else ()
    )
    if not signal.is_set():
        await asyncio.to_thread(
            commit, engine, rid, owner, query, selection, draft, finish, deadline
        )


def original_proof(db: Connection, owner: str, result: dict, anchors: list[list]) -> bool:
    """Check the original publication only. Never rank, propose or replace an old answer."""
    kind = retrieval.topic(result["query"])
    if kind == "unsupported" or result["reason"] != "ok":
        return False
    versions = {(a[3], a[4]) for a in anchors}
    if len(versions) != 1 or not versions <= {
        (s["id"], s["generation"]) for s in retrieval.allowed(db, owner)
    }:
        return False
    vid, generation = versions.pop()
    # Both supported document families have exactly four chunks, including the
    # introduction and any qualifications outside the highlighted passages.
    rows = sql(
        db,
        """SELECT c.id,c.ordinal,c.text,c.headings FROM chunk c
        JOIN index_entry i ON i.version_id=c.version_id AND i.chunk_id=c.id AND i.ordinal=c.ordinal
        WHERE c.version_id=? AND i.generation=? ORDER BY c.ordinal LIMIT 5""",
        vid,
        generation,
    )
    hits = tuple(
        retrieval.Hit(vid, generation, c.id, c.ordinal, c.text, tuple(json.loads(c.headings)), 0.0)
        for c in rows
    )
    selection = retrieval.Selection("ok", kind, hits, len(hits))
    # New calendar-aware answers carry the third article. Older verified
    # answers remain readable with their original four-clause proof.
    candidates = []
    current = evidence.sections(selection, result["query"])
    if current:
        candidates.append(current)
    legacy = evidence.sections(selection)
    if legacy and legacy != current:
        candidates.append(legacy)
    for required in candidates:
        if len(required) != len(anchors):
            continue
        if all(
            anchors[n - 1][2:]
            == [
                n,
                vid,
                generation,
                hit.chunk_id,
                hit.ordinal,
                start,
                start + len(quote),
                sha256(hit.text.encode()).hexdigest(),
            ]
            for n, (hit, quote) in enumerate(required, 1)
            for start in (hit.text.index(quote),)
        ) and result["text"] == evidence.render(kind, required):
            return True
    return False


def visible(db: Connection, owner: str, mid: str) -> list[dict] | None:
    result = row(
        db,
        """SELECT k.*,m.text,u.text AS query FROM knowledge_result k
       JOIN message m ON m.id=k.message_id AND m.role='assistant'
       JOIN agent_run r ON r.id=k.run_id AND r.output_message_id=m.id AND r.status='completed'
          AND r.channel='knowledge' AND r.conversation_id=m.conversation_id
       JOIN message u ON u.id=r.input_message_id AND u.conversation_id=m.conversation_id AND u.role='user'
       JOIN conversation c ON c.id=r.conversation_id
       WHERE c.owner_id=? AND k.message_id=?""",
        owner,
        mid,
    )
    if not result:
        return None
    anchors = [
        list(r) for r in sql(db, "SELECT * FROM citation WHERE message_id=? ORDER BY claim_no", mid)
    ]
    if len(anchors) != result["claim_count"] or result["seal"] != checksum(
        [mid, result["run_id"], result["reason"], result["text"], anchors]
    ):
        return None
    if not anchors:
        return []
    origin = row(db, "SELECT version_id FROM answer_origin WHERE message_id=?", mid)
    if not origin or any(a[3] != origin["version_id"] for a in anchors):
        return None
    provider = row(db, "SELECT provider_name FROM agent_run WHERE id=?", result["run_id"])
    structured = False
    if provider and provider["provider_name"] == hybrid_contract.PROVIDER:
        version = row(db, "SELECT format FROM document_version WHERE id=?", anchors[0][3])
        structured = bool(version and version["format"] in ("pdf", "docx"))
    if structured:
        from . import hybrid

        proof = hybrid.original_proof(db, owner, result, anchors)
    else:
        proof = original_proof(db, owner, result, anchors)
    if not proof:
        return None
    cards = [
        dict(r)
        for r in sql(
            db,
            """SELECT a.id,a.claim_no,a.version_id,a.chunk_id,a.generation,
        d.title,v.revision,v.filename,v.format,c.headings,c.first_paragraph,c.last_paragraph,
        substr(c.text,a.start+1,min(a.end-a.start,15)) AS preview
        FROM citation a JOIN chunk c ON c.id=a.chunk_id AND c.version_id=a.version_id
        JOIN document_version v ON v.id=c.version_id JOIN document d ON d.id=v.document_id
        WHERE a.message_id=? AND a.text_sha256=c.text_sha256 ORDER BY a.claim_no""",
            mid,
        ).mappings()
    ]
    return cards if len(cards) == len(anchors) else None


def project(db: Connection, owner: str, item: dict) -> None:
    if item["channel"] == "knowledge":
        item["partial_text"] = ""
        if item["role"] == "assistant":
            refs = visible(db, owner, item["id"])
            if refs is None:
                item["text"] = evidence.DENIED
            item["citations"] = refs or []
            for card in item["citations"]:
                card["heading"] = json.loads(card.pop("headings"))[-1]


def source(db: Connection, owner: str, ref: str) -> dict:
    item = row(db, "SELECT message_id FROM citation WHERE id=?", ref)
    if item:
        cards = visible(db, owner, item["message_id"])
        card = next((c for c in cards or [] if c["id"] == ref), None)
        if card:
            excerpt = row(
                db,
                """SELECT c.text,c.start AS chunk_start,a.start,a.end FROM citation a
                 JOIN chunk c ON c.id=a.chunk_id WHERE a.id=?""",
                ref,
            )
            result = dict(card, heading=json.loads(card.pop("headings"))[-1], **excerpt)
            if result.get("format") in ("pdf", "docx"):
                from . import hybrid

                result["location"] = hybrid.source_location(db, result)
            return result
    raise Problem(404, "NOT_FOUND")
