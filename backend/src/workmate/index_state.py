"""Read models distinguish a historical publication from effective use right now."""

from datetime import UTC, datetime

from sqlalchemy import Connection

from .store import row

LEASE = 60
PROFILE = {
    "profile": "offline-test",
    "algorithm": "sha256-center-v1",
    "dimension": 16,
    "encoding": "float64-le",
    "normalization": "l2",
}


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def in_window(v: dict, now: str) -> bool:
    return (v["effective_from"] is None or v["effective_from"] <= now) and (
        v["effective_to"] is None or now < v["effective_to"]
    )


def latest(db: Connection, vid: str) -> dict | None:
    record = row(
        db,
        "SELECT * FROM index_generation WHERE version_id=? ORDER BY generation DESC LIMIT 1",
        vid,
    )
    return dict(record) if record else None


def progress(generation: dict | None) -> dict | None:
    if not generation:
        return None
    # WAL readers may still see indexing after the writer won the deadline.
    return {key: generation[key] for key in (*PROFILE, "status", "error", "generation")}


def publication(db: Connection, did: str, now: str) -> dict | None:
    fact = row(
        db,
        """SELECT p.version_id,p.generation,p.published_at,
        v.effective_from,v.effective_to,d.active_version_id,g.status
        FROM publication p JOIN document d ON d.id=p.document_id
        JOIN document_version v ON v.id=p.version_id AND v.document_id=p.document_id
        JOIN index_generation g ON g.version_id=p.version_id AND g.generation=p.generation
        WHERE p.document_id=? AND p.version_id=d.active_version_id""",
        did,
    )
    if not fact:
        return None
    active = (
        fact["active_version_id"] == fact["version_id"]
        and fact["status"] == "ready"
        and in_window(dict(fact), now)
    )
    return {
        "version_id": fact["version_id"],
        "generation": fact["generation"],
        "published_at": fact["published_at"],
        "effective": active,
    }


def lifecycle(db: Connection) -> bool:
    # Historical migration fixtures exercise the unchanged 004/005 publication API.
    return bool(row(db, "SELECT 1 FROM sqlite_master WHERE type='table' AND name='withdrawal'"))


def withdrawn(db: Connection, vid: str) -> bool:
    return lifecycle(db) and bool(
        row(db, "SELECT 1 FROM withdrawn_version WHERE version_id=?", vid)
    )
