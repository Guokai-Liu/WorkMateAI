"""Single-process, synchronous mock builds. A generation owns its entries forever."""

import json
import math
import struct
import time
from hashlib import sha256

from sqlalchemy import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from .db import transaction
from .document_api import parse
from .document_store import Access
from .index_state import LEASE, PROFILE, latest, withdrawn
from .store import Problem, digest, row, sql

COORDINATES = ("start", "end", "source_start", "source_end", "byte_start", "byte_end")


def checksum(value: object) -> str:
    return digest(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


def target(
    db: Connection, access: Access, vid: str, *, historical: bool = False
) -> tuple[str, dict]:
    owner = access.check(db)
    found = row(
        db,
        """SELECT v.*,d.scope,d.title,d.category,d.version,d.active_version_id
        FROM document_version v JOIN document d ON d.id=v.document_id
        JOIN document_grant g ON g.scope=d.scope
        WHERE v.id=? AND g.employee_id=?""",
        vid,
        owner,
    )
    if not found or (not historical and withdrawn(db, vid)):
        raise Problem(404, "NOT_FOUND")
    return owner, dict(found)


def verify(ok: bool) -> None:
    if not ok:
        raise Problem(409, "INVALID_INDEX")


def source(db: Connection, version: dict) -> tuple[bytes, list[dict]]:
    pair = (version["document_id"], version["id"])
    blob = row(
        db, "SELECT content FROM document_original WHERE document_id=? AND version_id=?", *pair
    )
    verify(blob is not None)
    chunks = [
        dict(c)
        for c in sql(
            db, "SELECT * FROM chunk WHERE document_id=? AND version_id=? ORDER BY ordinal", *pair
        ).mappings()
    ]
    return blob["content"], chunks


def vector(text: str) -> bytes:
    # No network or process-dependent hash. Half-integer components cannot all vanish.
    components = [n - 127.5 for n in sha256(text.encode()).digest()[:16]]
    length = math.hypot(*components)
    return struct.pack("<16d", *(v / length for v in components))


def generate(chunks: list[dict]) -> list[tuple]:
    return [(c["version_id"], c["id"], c["ordinal"], vector(c["text"])) for c in chunks]


def prepare(version: dict, raw: bytes, chunks: list[dict]) -> list[tuple]:
    verify(len(raw) == version["byte_count"] and sha256(raw).hexdigest() == version["raw_sha256"])
    verify(version["format"] == version["filename"].rsplit(".", 1)[-1].lower())
    parsed = parse(version["filename"], raw)
    verify(version["rule"] == parsed["rule"])
    verify(len(parsed["chunks"]) == len(chunks) == version["chunk_count"])
    for c, p in zip(chunks, parsed["chunks"], strict=True):
        verify(
            all(
                c[k] == p[k]
                for k in ("text", "text_sha256", "first_paragraph", "last_paragraph", "ordinal")
            )
        )
        verify(json.loads(c["headings"]) == p["headings"])
        verify(all(c[k] == p["span"][k] for k in COORDINATES))
    entries = generate(chunks)
    validate(chunks, entries)
    verify(all(e[3] == vector(c["text"]) for e, c in zip(entries, chunks, strict=True)))
    return entries


def validate(chunks: list[dict], entries: list[tuple]) -> None:
    verify(len(entries) == len(chunks) > 0)
    for ordinal, (c, entry) in enumerate(zip(chunks, entries, strict=True), 1):
        verify(
            c["ordinal"] == ordinal
            and len(entry) == 4
            and entry[:3] == (c["version_id"], c["id"], ordinal)
        )
        data = entry[3]
        verify(isinstance(data, bytes) and len(data) == 128)
        values = struct.unpack("<16d", data)
        verify(
            all(math.isfinite(v) for v in values)
            and math.isclose(math.hypot(*values), 1.0, abs_tol=1e-12)
        )


def manifest(
    db: Connection, version: dict, generation: int, expected: list[tuple] | None = None
) -> str:
    raw, chunks = source(db, version)
    verify(len(chunks) == version["chunk_count"] and len(raw) == version["byte_count"])
    verify(sha256(raw).hexdigest() == version["raw_sha256"])
    entries = [
        tuple(r)
        for r in sql(
            db,
            """SELECT version_id,chunk_id,ordinal,vector FROM index_entry
         WHERE version_id=? AND generation=? ORDER BY ordinal""",
            version["id"],
            generation,
        )
    ]
    validate(chunks, entries)
    if expected is not None:
        verify(entries == expected)
    # Exclude the mutable document counter/pointer. A new draft does not alter an old index.
    frozen = {k: v for k, v in version.items() if k not in ("version", "active_version_id")}
    return checksum([PROFILE, generation, frozen, chunks, [e[3].hex() for e in entries]])


def recover_indexes(engine: Engine) -> None:
    with transaction(engine, True) as db:
        sql(
            db,
            """UPDATE index_generation SET status='failed',error='INTERRUPTED',http_status=409
               WHERE status='indexing'""",
        )


def result(vid: str, generation: int) -> dict:
    return {"version_id": vid, "generation": generation, "result": "built", "profile": PROFILE}


def expire_indexes(engine: Engine) -> None:
    """Reap abandoned writes, including failed cleanup after a long lock."""
    with transaction(engine) as db:
        if not row(
            db,
            "SELECT 1 FROM index_generation WHERE status='indexing' AND started<=? LIMIT 1",
            time.time() - LEASE,
        ):
            return
    with transaction(engine, True) as db:
        sql(
            db,
            """UPDATE index_generation SET status='failed',error='INTERRUPTED',http_status=409
             WHERE status='indexing' AND started<=?""",
            time.time() - LEASE,
        )


def reserve(engine: Engine, access: Access, vid: str, key: str, expected: int) -> tuple[int, bool]:
    with transaction(engine, True) as db:
        owner, v = target(db, access, vid)
        sql(
            db,
            """UPDATE index_generation SET status='failed',error='INTERRUPTED',http_status=409
              WHERE version_id=? AND status='indexing' AND started<=?""",
            vid,
            time.time() - LEASE,
        )
        decision = _reserve(db, owner, v, vid, key, expected)
    # Returning the stored failure inside the transaction would roll back expiry if raised.
    if isinstance(decision, Problem):
        raise decision
    return decision


def _reserve(
    db: Connection, owner: str, v: dict, vid: str, key: str, expected: int
) -> tuple[int, bool] | Problem:
    hit = row(
        db,
        "SELECT * FROM index_generation WHERE actor=? AND version_id=? AND request_key=?",
        owner,
        vid,
        key,
    )
    if hit:
        if hit["expected_version"] != expected:
            raise Problem(409, "KEY_CONFLICT")
        if hit["status"] == "failed":
            return Problem(hit["http_status"], hit["error"])
        if hit["status"] == "ready":
            return hit["generation"], True
    previous = latest(db, vid)
    if previous and previous["status"] == "indexing":
        raise Problem(409, "INDEX_BUSY")
    if v["version"] != expected:
        raise Problem(409, "VERSION_CONFLICT")
    gen = previous["generation"] + 1 if previous else 1
    sql(
        db,
        """INSERT INTO index_generation(document_id,version_id,generation,actor,request_key,
        expected_version,started,profile,algorithm,dimension,encoding,normalization,status)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'indexing')""",
        v["document_id"],
        vid,
        gen,
        owner,
        key,
        expected,
        time.time(),
        *PROFILE.values(),
    )
    return gen, False


def finish(
    engine: Engine, access: Access, version: dict, gen: int, original: tuple, entries: list[tuple]
) -> None:
    vid = version["id"]
    with transaction(engine, True) as db:
        owner, v = target(db, access, vid)
        current = latest(db, vid)
        if (
            not current
            or current["generation"] != gen
            or current["status"] != "indexing"
            or current["started"] <= time.time() - LEASE
        ):
            raise Problem(409, "INTERRUPTED")
        if v["version"] != current["expected_version"]:
            raise Problem(409, "VERSION_CONFLICT")
        verify(owner == current["actor"] and v == version and source(db, v) == original)
        verify(all(current[k] == value for k, value in PROFILE.items()))
        db.exec_driver_sql(
            """INSERT INTO index_entry(version_id,chunk_id,ordinal,vector,generation)
                          VALUES(?,?,?,?,?)""",
            [(*e, gen) for e in entries],
        )
        seal = manifest(db, v, gen, entries)
        # Evaluate the clock inside SQLite, even if execution stalls after binding.
        # Once this update wins, commit may cross the deadline. Readers see indexing until then.
        db.connection.driver_connection.create_function("wm_index_now", 0, lambda: time.time())
        changed = sql(
            db,
            """UPDATE index_generation SET status='ready',manifest=?,http_status=201
               WHERE version_id=? AND generation=? AND status='indexing'
                 AND generation=(SELECT max(generation) FROM index_generation WHERE version_id=?)
                 AND started + ? > wm_index_now()""",
            seal,
            vid,
            gen,
            vid,
            LEASE,
        )
        if changed.rowcount != 1:
            raise Problem(409, "INTERRUPTED")


def build(engine: Engine, access: Access, vid: str, key: str, expected: int) -> dict:
    gen, replayed = reserve(engine, access, vid, key, expected)
    if replayed:
        return result(vid, gen)
    try:
        with transaction(engine) as db:
            _, v = target(db, access, vid)
            original = source(db, v)
        entries = prepare(v, *original)
        finish(engine, access, v, gen, original, entries)
    except (
        Problem,
        SQLAlchemyError,
        ValueError,
        TypeError,
        LookupError,
        ArithmeticError,
        struct.error,
        RuntimeError,
        OSError,
    ) as exc:
        if isinstance(exc, Problem):
            failure = exc
        elif isinstance(exc, SQLAlchemyError):
            failure = Problem(503, "STORAGE")
        else:
            failure = Problem(409, "INVALID_INDEX")
        with transaction(engine, True) as db:
            sql(
                db,
                """UPDATE index_generation SET status='failed',error=?,http_status=?
                WHERE version_id=? AND generation=? AND status='indexing'""",
                failure.code,
                failure.status,
                vid,
                gen,
            )
            saved = row(
                db,
                "SELECT status,error,http_status FROM index_generation WHERE version_id=? AND generation=?",
                vid,
                gen,
            )
            if not saved or saved["status"] != "failed":
                raise Problem(503, "STORAGE") from None
            # Commit cleanup even after revocation, but never expose a stale receipt.
            try:
                target(db, access, vid)
            except Problem as denied:
                failure = denied
            else:
                failure = Problem(saved["http_status"], saved["error"])
        raise failure from None
    return result(vid, gen)
