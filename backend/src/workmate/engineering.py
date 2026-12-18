"""Whitelisted offline projections. No employee session or read grants for observers."""

import math
import re
import secrets
import struct
import time
from datetime import datetime
from typing import Literal

from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection

from . import (
    agent_tools,
    business,
    confirmations,
    devices,
    index_state,
    retrieval,
    telemetry,
    tickets,
)
from .db import visible_read
from .store import Problem, actor, digest, row, sql

ID = re.compile("[0-9a-f]{32}")
ROOT = "/api/v1/engineering"
CASES = {"policy": "device", "intranet": "network"}
PROFILES = {"top1": 1, "top3": 3}


def require(ok: object, status: int = 403) -> None:
    if not ok:
        raise Problem(
            status,
            {403: "FORBIDDEN", 404: "NOT_FOUND", 422: "INVALID_INPUT", 503: "UNAVAILABLE"}[status],
        )


def principal(db: Connection, token: str, csrf: str | None = None) -> dict | None:
    if not token or not telemetry.installed(db):
        return None
    grant = row(
        db,
        """SELECT scope FROM engineering_session s JOIN engineering_grant g USING(principal)
        WHERE token_hash=? AND expires>?""",
        digest(token),
        time.time(),
    )
    if not grant:
        return None
    expected = digest("csrf:" + token)
    if csrf is not None and not secrets.compare_digest(expected.encode(), csrf.encode()):
        raise Problem(403, "CSRF")
    return {
        "user_ref": "engineer",
        "role": "engineer",
        "name": "AI 工程",
        "csrf_token": expected,
        "scope": grant["scope"],
    }


def params(req: Request, names: set[str]) -> dict:
    require(
        len(req.headers.getlist("x-csrf-token")) <= 1
        and all(k in names and len(req.query_params.getlist(k)) == 1 for k in req.query_params),
        422,
    )
    return dict(req.query_params)


def identifier(value: str) -> str:
    require(isinstance(value, str) and ID.fullmatch(value), 503)
    return value


def ms(value: float | None) -> int | None:
    return (
        round(value * 1000)
        if type(value) in (float, int) and math.isfinite(value) and 0 <= value < 10**9
        else None
    )


def masked(kind: str, value: str) -> str:
    return digest(kind + ":" + value)[:16]


def elapsed(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 10**12 else None


def models(db: Connection, rid: str) -> list[dict]:
    result = []
    for r in sql(db, "SELECT * FROM trace_span WHERE run_id=? ORDER BY seq", rid).mappings():
        require(r["stage"] in telemetry.STAGES, 503)
        stage = r["stage"]
        result.append(
            {
                "stage": stage,
                "seq": len(result) + 1,
                "duration_ms": elapsed(r["duration_ms"]),
                "outcome": telemetry.safe(r["outcome"]),
                "usage": telemetry.counts(dict(r))
                if stage.startswith("embedding") or stage == "generation"
                else None,
            }
        )
    return result


def aggregate(calls: list[dict]) -> dict:
    return {
        k: sum(c[k] for c in calls) if calls and all(c[k] is not None for c in calls) else None
        for k in telemetry.COUNTS
    }


def authorized(db: Connection, scope: str, query: dict) -> list:
    # Bind both the original scope and current profile. A fresh switch cannot reassign a trace.
    return (
        sql(
            db,
            """SELECT r.id,r.created_at,r.ended_at,r.provider_name,r.model_alias,r.channel,r.status,r.error,
         r.attempts,x.request_id,t.phase,t.expires,f.status AS card,f.expires_at AS deadline
         FROM agent_run r JOIN conversation c ON r.conversation_id=c.id
         JOIN employee_profile p ON p.employee_id=c.owner_id
         JOIN employee e ON e.id=c.owner_id AND e.active=1
         JOIN trace_request x ON x.rowid=(SELECT min(y.rowid) FROM trace_request y WHERE y.run_id=r.id)
         LEFT JOIN assistant_turn t ON t.run_id=r.id LEFT JOIN confirmation f ON f.run_id=r.id
         WHERE x.scope=? AND x.owner_id=c.owner_id AND p.scope=x.scope AND r.provider_mode='mock'
         AND r.provider_name!='BailianRag' AND NOT EXISTS(SELECT 1 FROM it_staff WHERE employee_id=e.id)
         AND (? IS NULL OR r.id=?)
         AND (? IS NULL OR EXISTS(SELECT 1 FROM trace_request u WHERE u.request_id=? AND u.run_id=r.id AND u.scope=x.scope AND u.owner_id=x.owner_id))
         AND r.created_at BETWEEN ? AND ? ORDER BY r.created_at DESC,r.id DESC""",
            scope,
            query.get("run_ref"),
            query.get("run_ref"),
            query.get("request_id"),
            query.get("request_id"),
            query.get("from", 0),
            query.get("to", 1e11),
        )
        .mappings()
        .all()
    )


def summary(db: Connection, r, spans: list) -> dict:
    rid = identifier(r["id"])
    require(elapsed(r["attempts"]) is not None and r["channel"] in {"chat", "knowledge"}, 503)
    phase = r["phase"] or r["status"]
    err = telemetry.safe(r["error"])
    channel = r["channel"]
    if r["provider_name"] == devices.PROVIDER:
        channel = "agent"
    if r["status"] == "completed" and phase in ("failed", "interrupted", "cancelled"):
        err = {"failed": "agent_expired", "interrupted": "restart", "cancelled": "cancelled"}[phase]
    if phase == "active":
        phase = r["status"]
    if phase == "waiting_input" and time.time() >= r["expires"]:
        phase, err = "failed", "agent_expired"
    if r["card"]:
        channel = "confirmation"
        status = r["card"]
        if status == "pending" and business.now() >= datetime.fromisoformat(r["deadline"]):
            status = "expired"
        phase = confirmations.PHASE[status]
        err = status if phase == "failed" else None
    calls = [s["usage"] for s in spans if s["usage"] is not None]
    # Attempts are reservations, not observations. Never invent calls or fill partial totals.
    incomplete = (channel == "chat" or r["provider_name"] == "BailianRagMock") and r[
        "attempts"
    ] > len(calls)
    duration = ms(r["ended_at"] - r["created_at"]) if r["ended_at"] is not None else None
    if channel == "confirmation" or phase == "waiting_input":
        duration = None
    if channel == "confirmation":
        last = row(db, "SELECT created_at FROM run_event WHERE run_id=? AND seq=2", rid)
        if last:
            duration = ms(last["created_at"] - r["created_at"])
    return {
        "run_ref": rid,
        "request_id": identifier(r["request_id"]),
        "status": phase,
        "channel": channel,
        "created_at": r["created_at"],
        "duration_ms": duration,
        "attempts": r["attempts"],
        "model_calls": None if incomplete else len(calls),
        "usage": aggregate([] if incomplete else calls),
        "cost": None,
        "error_code": err,
    }


def listing(db: Connection, scope: str, q: dict) -> dict:
    for name in ("from", "to", "limit"):
        if name in q:
            require(re.fullmatch("[0-9]{1,10}", q[name]), 422)
            q[name] = int(q[name])
    limit = q.get("limit", 30)
    require(1 <= limit <= 100, 422)
    if "from" in q or "to" in q:
        require("from" in q and "to" in q and 0 <= q["to"] - q["from"] <= 31 * 86400, 422)
    for key in ("request_id", "run_ref", "cursor"):
        if key in q:
            require(ID.fullmatch(q[key]), 422)
    if "status" in q:
        require(
            q["status"]
            in {
                "failed",
                "completed",
                "queued",
                "running",
                "interrupted",
                "waiting_confirmation",
                "waiting_input",
                "cancelled",
            },
            422,
        )
    if "error_code" in q:
        require(re.fullmatch("[a-z_]{1,48}", q["error_code"]), 422)
    result = []
    cursor = q.get("cursor")
    for r in authorized(db, scope, q):
        item = summary(db, r, models(db, r["id"]))
        if any(k in q and q[k] != item[k] for k in ("status", "error_code")):
            continue
        if cursor:
            if cursor == item["run_ref"]:
                cursor = None
            continue
        result.append(item)
        if len(result) > limit:
            break
    require(not cursor, 404)
    return {
        "items": result[:limit],
        "next_cursor": result[limit - 1]["run_ref"] if len(result) > limit else None,
    }


def trace(db: Connection, scope: str, rid: str) -> dict:
    require(ID.fullmatch(rid), 404)
    rows = authorized(db, scope, {"run_ref": rid})
    require(rows, 404)
    if row(
        db,
        """SELECT 1 FROM knowledge_result k JOIN answer_origin a USING(message_id)
        JOIN cleanup_job j ON j.version_id=a.version_id AND j.generation=0
        WHERE k.run_id=? AND j.state='done'""",
        rid,
    ):
        raise Problem(410, "GONE")
    spans = models(db, rid)
    info = summary(db, rows[0], spans)
    tools = []
    for call in sql(
        db,
        "SELECT step,tool_name,status,duration_ms,error_code FROM tool_call WHERE run_id=? ORDER BY step",
        rid,
    ).mappings():
        tools.append(
            {
                "step": call["step"],
                "name": agent_tools.LABELS.get(call["tool_name"], "其他"),
                "status": call["status"],
                "duration_ms": elapsed(call["duration_ms"]) if call["status"] == "ok" else None,
                "error_code": telemetry.safe(call["error_code"]),
            }
        )
    for (name,) in sql(
        db,
        "SELECT tool_name FROM device_call WHERE run_id=? UNION ALL SELECT tool_name FROM ticket_call WHERE run_id=?",
        rid,
        rid,
    ):
        tools.append(
            {
                "step": 1,
                "name": agent_tools.LABELS.get(name, "其他"),
                "status": "ok",
                "duration_ms": None,
                "error_code": None,
            }
        )
    refs = [
        masked("chunk", c)
        for (c,) in sql(
            db,
            """SELECT c.chunk_id FROM knowledge_result k JOIN citation c ON c.message_id=k.message_id
        JOIN document_version v ON v.id=c.version_id JOIN document d ON d.id=v.document_id
        JOIN conversation z ON z.id=(SELECT conversation_id FROM agent_run WHERE id=k.run_id)
        JOIN read_scope s ON s.employee_id=z.owner_id AND s.scope=d.scope
        JOIN answer_origin a ON a.message_id=k.message_id AND a.version_id=v.id
        WHERE k.run_id=? AND d.scope=? AND d.active_version_id=v.id
        AND (v.effective_from IS NULL OR v.effective_from<=?) AND (v.effective_to IS NULL OR v.effective_to>?)
        AND NOT EXISTS(SELECT 1 FROM withdrawn_version WHERE version_id=v.id)
        ORDER BY c.claim_no""",
            rid,
            scope,
            index_state.utc_now(),
            index_state.utc_now(),
        )
    ]
    links = []
    card = row(
        db,
        "SELECT id,run_id,source_run_id FROM confirmation WHERE run_id=? OR source_run_id=?",
        rid,
        rid,
    )
    if card and authorized(db, scope, {"run_ref": card["run_id"]}):
        for action, ref in sql(
            db,
            "SELECT operation,id FROM action_audit WHERE confirmation_id=? ORDER BY rowid",
            card["id"],
        ):
            if action == "approval" and not row(
                db,
                "SELECT 1 FROM application WHERE confirmation_id=? AND scope=?",
                card["id"],
                scope,
            ):
                continue
            links.append({"operation": action, "ref": masked("audit", ref)})
        other = card["run_id"] if card["run_id"] != rid else card["source_run_id"]
        if authorized(db, scope, {"run_ref": other}):
            links.append({"operation": "related", "ref": identifier(other)})
    for (ref,) in sql(
        db,
        "SELECT parent_run_id FROM assistant_turn WHERE run_id=? AND parent_run_id IS NOT NULL UNION SELECT run_id FROM assistant_turn WHERE parent_run_id=?",
        rid,
        rid,
    ):
        if authorized(db, scope, {"run_ref": ref}):
            links.append({"operation": "related", "ref": identifier(ref)})
    error = info["error_code"]
    if error and not any(s["outcome"] == error for s in spans):
        spans.append({"stage": "run", "outcome": error, "duration_ms": None, "usage": None})
    return dict(
        info,
        spans=spans,
        tools=tools,
        links=links,
        retrieval_refs=refs,
        errors=[error] if error else [],
    )


class Preview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    dev_case_id: str = Field(min_length=1, max_length=40)
    profile_ids: list[Literal["top1", "top3"]] = Field(min_length=1, max_length=2)


def sources(db: Connection, scope: str) -> list[dict]:
    now = index_state.utc_now()
    return [
        dict(r)
        for r in sql(
            db,
            """SELECT v.id,p.generation,g.manifest,v.raw_sha256
        FROM document d JOIN publication p ON p.document_id=d.id AND p.version_id=d.active_version_id
        JOIN document_version v ON v.id=p.version_id AND v.document_id=d.id
        JOIN index_generation g ON g.document_id=d.id AND g.version_id=v.id AND g.generation=p.generation
        WHERE d.scope=? AND g.status='ready' AND v.raw_sha256 IN (?,?)
        AND NOT EXISTS(SELECT 1 FROM withdrawn_version WHERE version_id=v.id)
        AND (v.effective_from IS NULL OR v.effective_from<=?) AND (v.effective_to IS NULL OR v.effective_to>?)
        AND g.profile=? AND g.algorithm=? AND g.dimension=? AND g.encoding=? AND g.normalization=? ORDER BY v.id""",
            scope,
            agent_tools.SOURCES["device"][1],
            agent_tools.SOURCES["network"][1],
            now,
            now,
            *index_state.PROFILE.values(),
        ).mappings()
    ]


def preview(db: Connection, scope: str, body: Preview) -> dict:
    require(body.dev_case_id in CASES)
    require(len(set(body.profile_ids)) == len(body.profile_ids), 422)
    question = agent_tools.SOURCES[CASES[body.dev_case_id]][0]
    start = time.monotonic()
    docs = sources(db, scope)
    result = []
    for profile in body.profile_ids:
        try:
            selection = retrieval.select(db, docs, question, k=PROFILES[profile])
        except (
            Problem,
            struct.error,
            ValueError,
            LookupError,
            RuntimeError,
            TypeError,
            ArithmeticError,
        ):
            raise Problem(503, "UNAVAILABLE") from None
        hits = [
            {"ref": masked("chunk", h.chunk_id), "score": round(h.score, 5), "neighbor": h.neighbor}
            for h in selection.hits
        ]
        result.append(
            {"profile": profile, "reason": telemetry.safe(selection.reason), "hits": hits}
        )
    require(docs == sources(db, scope), 503)
    return {"rankings": result, "latency_ms": ms(time.monotonic() - start)}


def install(app: FastAPI) -> None:
    from .api import BASE, token

    engine = app.state.engine

    def read(req: Request, fn, management=False):
        def access(db):
            csrf = req.headers.get("x-csrf-token", None if req.method == "GET" else "")
            require(
                app.state.identity[0] == "mock"
                and (not app.state.runner.rag or app.state.runner.rag.mode == "simulation")
            )
            if management:
                user = actor(db, token(req), csrf)
                require(user["role"] == "it")
                return user
            user = principal(db, token(req), csrf)
            if not user:
                actor(db, token(req), csrf)
                raise Problem(403, "FORBIDDEN")
            return user["scope"]

        with visible_read(engine) as db:
            who = access(db)
            result = fn(db, who)
        with visible_read(engine) as db:
            require(access(db) == who)
        return result

    @app.get(ROOT + "/runs")
    def runs(req: Request):
        q = params(
            req, {"limit", "cursor", "from", "to", "request_id", "run_ref", "status", "error_code"}
        )
        return read(req, lambda db, s: listing(db, s, q))

    @app.get(ROOT + "/runs/{rid}/trace")
    def detail(req: Request, rid: str):
        params(req, set())
        return read(req, lambda db, s: trace(db, s, rid))

    @app.post(ROOT + "/retrieval-preview")
    def debug(req: Request, body: Preview):
        params(req, set())
        return read(req, lambda db, s: preview(db, s, body))

    @app.get(BASE + "/it/backlog")
    def backlog(req: Request):
        params(req, set())

        def fetch(db, user):
            items = [
                dict(r)
                for r in sql(
                    db,
                    f"""SELECT number,status,version,updated_at FROM ticket
              WHERE {tickets.ACL} AND status IN ('open','in_progress','waiting_user') ORDER BY updated_at,number""",
                    *tickets.scope(user),
                ).mappings()
            ]
            return {"items": items, "total": len(items)}

        return read(req, fetch, True)
