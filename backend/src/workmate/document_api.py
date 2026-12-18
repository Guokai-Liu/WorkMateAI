"""Bounded single-document ingress. No FastAPI body parameter or multipart buffering."""

import asyncio
import base64
import json
import re
import subprocess
import sys
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from threading import BoundedSemaphore
from typing import Literal

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import Engine
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from .api import DOCUMENTS, Limit, token
from .db import transaction
from .document_store import Access, Submission, commit, listing
from .documents import MAX_BYTES, TIME_LIMIT
from .store import Problem

ROOT = DOCUMENTS
VERSIONS = ROOT + "/{did}/versions"
READ_SECONDS = 10
WORKER = Path(__file__).with_name("document_worker.py")


class Metadata(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    filename: str = Field(min_length=1, max_length=255)
    effective_from: str | None = None
    effective_to: str | None = None

    @field_validator("effective_from", "effective_to")
    @classmethod
    def utc(cls, value: str | None) -> str | None:
        if value is not None:
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
                raise ValueError
            datetime.fromisoformat(value)
        return value


class Create(Metadata):
    title: str = Field(min_length=1, max_length=120)
    scope: Literal["north", "south"]
    category: Literal["policy", "guide"]


class Revise(Metadata):
    expected_version: int = Field(ge=1, lt=2**62)


def unique_object(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def metadata(req: Request, revise: bool) -> dict:
    try:
        (encoded,) = req.headers.getlist("x-document-meta")
        if len(encoded) > 4096:
            raise ValueError
        data = base64.b64decode(encoded, validate=True)
        if base64.b64encode(data).decode() != encoded:
            raise ValueError
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object)
        model = (Revise if revise else Create).model_validate(obj)
        if (
            model.effective_from
            and model.effective_to
            and model.effective_from >= model.effective_to
        ):
            raise ValueError
        for label in (model.filename, getattr(model, "title", "")):
            if not label.isprintable() or label != label.strip():
                raise ValueError
        if len(model.filename.encode()) > 255:
            raise ValueError
        return model.model_dump()
    except ValueError, RecursionError:
        raise Problem(422, "INVALID_METADATA") from None


def preflight(engine: Engine, access: Access, req: Request) -> tuple[dict, str]:
    with transaction(engine) as db:
        access.check(db)
        if len(req.headers.getlist("x-csrf-token")) != 1:
            raise Problem(403, "CSRF")
        keys = req.headers.getlist("idempotency-key")
        if len(keys) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", keys[0]):
            raise Problem(422, "INVALID_KEY")
        if req.url.query:
            raise Problem(422, "INVALID_INPUT")
        meta = metadata(req, access.did is not None)
        if not access.did:
            access.check(db, meta["scope"])
        return meta, keys[0]


async def read_file(req: Request) -> bytes:
    if (
        req.headers.getlist("content-type") != ["application/octet-stream"]
        or "content-encoding" in req.headers
    ):
        raise Problem(415, "MEDIA_TYPE")
    lengths = req.headers.getlist("content-length")
    if lengths and (
        len(lengths) != 1
        or not re.fullmatch("[0-9]{1,10}", lengths[0])
        or "transfer-encoding" in req.headers
    ):
        raise Problem(400, "INVALID_LENGTH")
    expected = int(lengths[0]) if lengths else None
    if expected is not None and expected > MAX_BYTES:
        raise Problem(413, "TOO_LONG")
    raw = bytearray()
    try:
        async with asyncio.timeout(READ_SECONDS):
            async for block in req.stream():
                if len(raw) + len(block) > MAX_BYTES:
                    raise Problem(413, "TOO_LONG")
                if expected is not None and len(raw) + len(block) > expected:
                    raise Problem(400, "INVALID_LENGTH")
                raw.extend(block)
    except TimeoutError:
        raise Problem(408, "READ_TIMEOUT") from None
    except ClientDisconnect:
        raise Problem(400, "DISCONNECTED") from None
    if expected is not None and len(raw) != expected:
        raise Problem(400, "INVALID_LENGTH")
    return bytes(raw)


def parse(filename: str, raw: bytes) -> dict:
    try:
        # Text formats stay on the stdlib-only parser. Structured formats need
        # the optional PDF/DOCX packages from the isolated server environment.
        isolated = ["-S"] if filename.rsplit(".", 1)[-1].lower() in ("md", "txt") else []
        # run() kills and reaps the child on timeout. The child never gets a database path.
        result = subprocess.run(
            [sys.executable, "-I", "-B", *isolated, str(WORKER)],
            input=filename.encode() + b"\n" + raw,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
            timeout=TIME_LIMIT,
            check=True,
        )
        parsed = json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        raise Problem(504, "PARSE_TIMEOUT") from None
    except OSError, subprocess.CalledProcessError, ValueError:
        raise Problem(503, "PARSER_UNAVAILABLE") from None
    if code := parsed.get("error"):
        if code == "parse_timeout":
            raise Problem(504, "PARSE_TIMEOUT")
        if code in ("unsupported_format", "binary_content", "invalid_utf8"):
            raise Problem(415, "INVALID_DOCUMENT")
        raise Problem(422, "INVALID_DOCUMENT")
    return parsed


def ingest(engine: Engine, access: Access, key: str, meta: dict, raw: bytes) -> dict:
    request = Submission(access, key, meta, sha256(raw).hexdigest())
    with transaction(engine) as db:
        _, receipt = request.inspect(db)
    if receipt:
        return receipt
    parsed = parse(meta["filename"], raw)
    return commit(engine, request, raw, parsed)


def install_documents(app: FastAPI) -> None:
    engine = app.state.engine
    slots = app.state.document_slots = BoundedSemaphore(2)

    async def upload(req: Request, did: str | None = None) -> dict:
        access = Access(token(req), req.headers.get("x-csrf-token", ""), did)
        meta, key = await run_in_threadpool(preflight, engine, access, req)
        if not slots.acquire(blocking=False):
            raise Problem(503, "INGEST_BUSY")
        try:
            raw = await read_file(req)
            return await run_in_threadpool(ingest, engine, access, key, meta, raw)
        finally:
            slots.release()

    @app.post(ROOT, status_code=201)
    async def create(req: Request) -> dict:
        return await upload(req)

    @app.post(VERSIONS, status_code=201)
    async def revise(req: Request, did: str) -> dict:
        return await upload(req, did)

    @app.get(ROOT)
    def documents(req: Request, cursor: str | None = None, limit: Limit = 20) -> dict:
        return listing(engine, Access(token(req)), cursor, limit)

    @app.get(VERSIONS)
    def versions(req: Request, did: str, cursor: str | None = None, limit: Limit = 20) -> dict:
        return listing(engine, Access(token(req), did=did), cursor, limit)
