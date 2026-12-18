"""IT-only plain-text review and explicit, atomic first publication."""

import asyncio
import json
import re
from typing import Annotated

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from . import index_state as state
from .api import BASE, Limit, token
from .db import transaction, visible_read
from .document_api import unique_object
from .document_store import Access
from .indexing import build, checksum, manifest, target, verify
from .store import Problem, row, sql

PATH = BASE + "/document-versions/{vid}"
Number = Annotated[int, Field(ge=1, lt=2**62)]
Hash = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class Reindex(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expected_version: Number


class Publish(Reindex):
    generation: Number
    raw_sha256: Hash
    effective_from: str | None
    effective_to: str | None
    review_sha256: Hash
    confirm: bool
    replaces: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")


def review(owner: str, v: dict, g: dict) -> dict:
    return {
        "expected_version": v["version"],
        "generation": g["generation"],
        "raw_sha256": v["raw_sha256"],
        "effective_from": v["effective_from"],
        "effective_to": v["effective_to"],
        "review_sha256": checksum([owner, v, g["generation"], g["manifest"]]),
    }


def preview(engine: Engine, access: Access, vid: str, cursor: str | None, limit: int) -> dict:
    with visible_read(engine) as db:
        owner, v = target(db, access, vid)
        after = 0
        if cursor is not None:
            anchor = row(db, "SELECT ordinal FROM chunk WHERE id=? AND version_id=?", cursor, vid)
            if not anchor:
                raise Problem(404, "NOT_FOUND")
            after = anchor["ordinal"]
        items = [
            dict(r)
            for r in sql(
                db,
                """SELECT id,ordinal,headings,first_paragraph,last_paragraph,
            start,end,source_start,source_end,byte_start,byte_end,text,text_sha256
            FROM chunk WHERE version_id=? AND ordinal>? ORDER BY ordinal LIMIT ?""",
                vid,
                after,
                limit + 1,
            ).mappings()
        ]
        for item in items:
            item["headings"] = json.loads(item["headings"])
        g = state.latest(db, vid)
        fact = state.publication(db, v["document_id"], state.utc_now())
        ready = g and g["status"] == "ready" and not fact and not v["active_version_id"]
        replacement = None
        if (
            g
            and g["status"] == "ready"
            and fact
            and state.lifecycle(db)
            and row(
                db,
                "SELECT 1 FROM document_version WHERE id=? AND revision<?",
                fact["version_id"],
                v["revision"],
            )
            and not row(db, "SELECT 1 FROM publication WHERE version_id=?", vid)
        ):
            replacement = dict(review(owner, v, g), replaces=fact["version_id"])
        return {
            "replacement": replacement,
            "version": {
                k: v[k]
                for k in (
                    "id",
                    "document_id",
                    "scope",
                    "title",
                    "category",
                    "version",
                    "revision",
                    "raw_sha256",
                    "rule",
                    "chunk_count",
                    "effective_from",
                    "effective_to",
                )
            },
            "index": state.progress(g),
            "publication": fact,
            "review": review(owner, v, g) if ready else None,
            "items": items[:limit],
            "next_cursor": items[limit - 1]["id"] if len(items) > limit else None,
        }


def receipt(
    did: str, vid: str, generation: int, version: int, at: str, replaced: bool = False
) -> dict:
    # This describes a past commit, never a claim about the current clock.
    return {
        "document_id": did,
        "version_id": vid,
        "generation": generation,
        "version": version,
        "published_at": at,
        "result": "replacement_recorded" if replaced else "first_publication_recorded",
    }


def publish(engine: Engine, access: Access, vid: str, key: str, body: Publish) -> dict:
    # Exclude the new optional field for exact replay of 004-007 fingerprints.
    fields = body.model_dump(exclude=set() if body.replaces else {"replaces"})
    fingerprint = checksum(fields)
    with transaction(engine, True) as db:
        owner, v = target(db, access, vid, historical=True)
        did = v["document_id"]
        prior = row(db, "SELECT * FROM publication WHERE version_id=?", vid)
        if prior and (prior["actor"], prior["version_id"], prior["request_key"]) == (
            owner,
            vid,
            key,
        ):
            if prior["fingerprint"] != fingerprint:
                raise Problem(409, "KEY_CONFLICT")
            return receipt(
                did,
                vid,
                prior["generation"],
                prior["document_version"],
                prior["published_at"],
                bool(body.replaces),
            )
        if state.withdrawn(db, vid):
            raise Problem(404, "NOT_FOUND")
        modern = state.lifecycle(db)
        if prior:
            raise Problem(409, "ALREADY_PUBLISHED")
        if v["active_version_id"] != body.replaces:
            raise Problem(409, "STALE_REVIEW")
        if body.replaces and (
            not modern
            or not row(
                db,
                """SELECT 1 FROM publication p JOIN document_version v ON v.id=p.version_id
               WHERE p.document_id=? AND p.version_id=? AND v.revision<?
               AND NOT EXISTS(SELECT 1 FROM withdrawn_version WHERE version_id=p.version_id)""",
                did,
                body.replaces,
                v["revision"],
            )
        ):
            raise Problem(409, "STALE_REVIEW")
        if not body.confirm:
            raise Problem(422, "CONFIRM_REQUIRED")
        if body.expected_version != v["version"]:
            raise Problem(409, "VERSION_CONFLICT")
        g = state.latest(db, vid)
        if not g or g["status"] != "ready" or g["generation"] != body.generation:
            raise Problem(409, "INDEX_NOT_READY")
        if review(owner, v, g) != body.model_dump(exclude={"confirm", "replaces"}):
            raise Problem(409, "STALE_REVIEW")
        verify(all(g[k] == value for k, value in state.PROFILE.items()))
        verify(g["manifest"] == manifest(db, v, g["generation"]))
        now = state.utc_now()
        if not state.in_window(v, now):
            raise Problem(409, "OUTSIDE_WINDOW")

        def move_pointer() -> None:
            changed = sql(
                db,
                """UPDATE document SET active_version_id=?,version=version+1
                 WHERE id=? AND version=? AND active_version_id IS ?""",
                vid,
                did,
                v["version"],
                body.replaces,
            )
            if changed.rowcount != 1:
                raise Problem(409, "VERSION_CONFLICT")

        if not modern:
            move_pointer()
        inserted = sql(
            db,
            """INSERT INTO publication(document_id,version_id,generation,document_version,
             published_at,actor,request_key,fingerprint) VALUES(?,?,?,?,?,?,?,?)""",
            did,
            vid,
            body.generation,
            v["version"] + 1,
            now,
            owner,
            key,
            fingerprint,
        )
        if inserted.rowcount != 1:
            raise Problem(503, "STORAGE")
        if (
            body.replaces
            and sql(db, "INSERT INTO retirement VALUES(?,?)", body.replaces, vid).rowcount != 1
        ):
            raise Problem(503, "STORAGE")
        if modern:
            move_pointer()
        if not state.in_window(v, state.utc_now()):
            raise Problem(409, "OUTSIDE_WINDOW")
        return receipt(did, vid, body.generation, v["version"] + 1, now, bool(body.replaces))


async def command(
    req: Request, vid: str | None, model: type[BaseModel], *, did: str | None = None
) -> tuple:
    access = Access(token(req), req.headers.get("x-csrf-token", ""), did)

    def check() -> None:
        with transaction(req.app.state.engine) as db:
            if vid is None:
                access.check(db)
            else:
                target(db, access, vid, historical=model is Publish)

    await run_in_threadpool(check)
    if len(req.headers.getlist("x-csrf-token")) != 1:
        raise Problem(403, "CSRF")
    keys = req.headers.getlist("idempotency-key")
    if len(keys) != 1 or not re.fullmatch("[A-Za-z0-9_-]{1,100}", keys[0]):
        raise Problem(422, "INVALID_KEY")
    if (
        req.url.query
        or req.headers.getlist("content-type") != ["application/json"]
        or "content-encoding" in req.headers
    ):
        raise Problem(415, "MEDIA_TYPE")
    raw = bytearray()
    try:
        async with asyncio.timeout(10):
            async for block in req.stream():
                if len(raw) + len(block) > 4096:
                    raise Problem(413, "TOO_LONG")
                raw.extend(block)
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        return access, keys[0], model.model_validate(obj)
    except ValueError, RecursionError:
        raise Problem(422, "INVALID_INPUT") from None
    except TimeoutError:
        raise Problem(408, "READ_TIMEOUT") from None
    except ClientDisconnect:
        raise Problem(400, "DISCONNECTED") from None


def install_publication(app: FastAPI) -> None:
    engine = app.state.engine
    slots = app.state.document_slots

    @app.get(PATH + "/chunks")
    def chunks(req: Request, vid: str, cursor: str | None = None, limit: Limit = 20) -> dict:
        return preview(engine, Access(token(req)), vid, cursor, limit)

    @app.post(PATH + "/reindex", status_code=201)
    async def reindex(req: Request, vid: str) -> dict:
        access, key, body = await command(req, vid, Reindex)
        if not slots.acquire(blocking=False):
            raise Problem(503, "INGEST_BUSY")
        try:
            return await run_in_threadpool(build, engine, access, vid, key, body.expected_version)
        finally:
            slots.release()

    @app.post(PATH + "/publish", status_code=201)
    async def first_publish(req: Request, vid: str) -> dict:
        access, key, body = await command(req, vid, Publish)
        return await run_in_threadpool(publish, engine, access, vid, key, body)
