"""Task-local numeric observations, flushed by the existing finish transaction."""

import time
from contextvars import ContextVar
from functools import wraps

from sqlalchemy import Connection

from .store import row, sql

COUNTS = ("prompt_tokens", "completion_tokens", "total_tokens")
CODES = frozenset(
    [
        "stop",
        "ok",
        "timeout",
        "auth",
        "network",
        "rate_limit",
        "server",
        "blocked",
        "length",
        "protocol",
        "redirect",
        "empty",
        "storage",
        "cancelled",
        "interrupted",
        "restart",
        "retry_budget",
        "configuration",
        "unavailable",
        "mode_changed",
        "orphan",
        "continuation",
        "agent_rejected",
        "agent_unavailable",
        "agent_changed",
        "agent_expired",
        "agent_unsupported",
        "agent_timeout",
        "agent_limit",
        "agent_protocol",
        "agent_denied",
        "rag_low",
        "rag_rejected",
        "low_relevance",
        "no_evidence",
        "conflict",
        "invalid",
    ]
)
STAGES = {
    "preflight",
    "embedding_documents",
    "embedding_question",
    "generation",
    "retrieval",
    "verification",
}
_active: ContextVar[tuple[str, list] | None] = ContextVar("offline_trace", default=None)
_tokens: ContextVar[dict | None] = ContextVar("offline_counts", default=None)


def safe(value: str | None) -> str | None:
    return value if value is None or value in CODES else "other"


def counts(raw: dict | None) -> dict:
    data = raw if type(raw) is dict else {}
    values = {k: v if type(v := data.get(k)) is int and 0 <= v <= 10**9 else None for k in COUNTS}
    i, o, t = values.values()
    if t is not None and ((i or 0) + (o or 0) > t or (None not in (i, o) and i + o != t)):
        return dict.fromkeys(COUNTS)
    return values


def tracked(fn):
    @wraps(fn)
    async def run(self, rid, req):
        token = _active.set(
            (rid, [])
            if self.provider.identity[0] == "mock"
            and (not self.rag or self.rag.mode == "simulation")
            else None
        )
        saved = _tokens.set(None)
        try:
            return await fn(self, rid, req)
        finally:
            _active.reset(token)
            _tokens.reset(saved)

    return run


def observed(stage: str, start: float, outcome: str, usage: dict | None = None) -> None:
    task = _active.get()
    if task and stage in STAGES:
        task[1].append(
            (
                stage,
                max(0, round((time.monotonic() - start) * 1000)),
                safe(outcome),
                *counts(usage).values(),
            )
        )


def entered() -> None:
    marker = _tokens.get()
    if marker is not None:
        marker["entered"] = True


def capture(data: dict) -> None:
    observed_counts = _tokens.get()
    if observed_counts is not None:
        observed_counts.update(counts(data))


async def measured(stage: str, awaitable):
    start = time.monotonic()
    token = _tokens.set({})
    outcome = "other"
    try:
        value = await awaitable
        outcome = "ok"
        return value
    finally:
        data = _tokens.get() or {}
        if stage != "retrieval" and not data.get("entered"):
            stage = "preflight"
        observed(stage, start, outcome, data)
        _tokens.reset(token)


def installed(db: Connection) -> bool:
    return bool(row(db, "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trace_request'"))


def bind(db: Connection, ref: str, rid: str, operation: str, *, created: bool = False) -> None:
    if not installed(db):
        return
    sql(
        db,
        """INSERT INTO trace_request SELECT ?,r.id,c.owner_id,p.scope,?
        FROM agent_run r JOIN conversation c ON c.id=r.conversation_id
        JOIN employee_profile p ON p.employee_id=c.owner_id
        WHERE r.id=? AND r.provider_mode='mock' AND r.provider_name!='BailianRag'
        AND (? OR EXISTS (SELECT 1 FROM trace_request x WHERE x.run_id=r.id
        AND x.owner_id=c.owner_id AND x.scope=p.scope))""",
        ref,
        operation,
        rid,
        created,
    )


def flush(db: Connection, rid: str) -> None:
    task = _active.get()
    if (
        not task
        or task[0] != rid
        or not installed(db)
        or not row(db, "SELECT 1 FROM trace_request WHERE run_id=?", rid)
    ):
        return
    for seq, item in enumerate(task[1], 1):
        sql(
            db, "INSERT INTO trace_span VALUES(?,?,?,?,?,?,?,?) RETURNING seq", rid, seq, *item
        ).scalar_one()
