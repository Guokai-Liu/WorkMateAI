"""All functions take an existing short-lived SQLAlchemy unit of work."""

import hashlib
import json
import secrets
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import Connection

if TYPE_CHECKING:
    from .rag import RagConfig


class Problem(Exception):
    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def uid() -> str:
    return uuid4().hex


def sql(db: Connection, query: str, *args):
    return db.exec_driver_sql(query, args)


def row(db: Connection, query: str, *args):
    return sql(db, query, *args).mappings().first()


def actor(db: Connection, token: str, csrf: str | None = None):
    user = row(
        db,
        """SELECT e.id AS user_ref,e.name,
        CASE WHEN i.employee_id IS NULL THEN 'employee' ELSE 'it' END AS role
        FROM employee e JOIN session s ON s.employee_id=e.id
        LEFT JOIN it_staff i ON i.employee_id=e.id WHERE s.token_hash=? AND s.expires>? AND e.active=1""",
        digest(token),
        time.time(),
    )
    if not user:
        if (
            token
            and row(db, "SELECT 1 FROM sqlite_master WHERE name='engineering_session'")
            and row(
                db,
                "SELECT 1 FROM engineering_session WHERE token_hash=? AND expires>?",
                digest(token),
                time.time(),
            )
        ):
            raise Problem(403, "FORBIDDEN")
        raise Problem(401, "SESSION_EXPIRED")
    expected = digest("csrf:" + token)
    if csrf is not None and not secrets.compare_digest(expected.encode(), csrf.encode()):
        raise Problem(403, "CSRF")
    return dict(user, csrf_token=expected)


def owned(db: Connection, cid: str, owner: str):
    c = row(db, "SELECT * FROM conversation WHERE id=? AND owner_id=?", cid, owner)
    if not c:
        raise Problem(404, "NOT_FOUND")
    return c


def replay(db: Connection, scope: tuple, body: dict) -> tuple[str, str | None]:
    fingerprint = digest(
        json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    )
    hit = row(
        db,
        """SELECT digest,resource FROM idempotency_record
        WHERE actor=? AND operation=? AND target=? AND request_key=?""",
        *scope,
    )
    if hit and hit["digest"] != fingerprint:
        raise Problem(409, "KEY_CONFLICT")
    return fingerprint, hit["resource"] if hit else None


def record(db: Connection, scope: tuple, fingerprint: str, resource: str) -> None:
    sql(db, "INSERT INTO idempotency_record VALUES(?,?,?,?,?,?)", *scope, fingerprint, resource)


def conversations(db: Connection, owner: str, cursor: str | None, limit: int) -> dict:
    clause = ""
    args = [owner]
    if cursor:
        prev = owned(db, cursor, owner)
        clause = " AND (c.updated_at,c.id)<(?,?)"
        args.extend([prev["updated_at"], cursor])
    items = [
        dict(r)
        for r in sql(
            db,
            """SELECT c.id,c.title,c.updated_at,r.id AS active_run_id,
        EXISTS(SELECT 1 FROM agent_run f WHERE f.conversation_id=c.id AND f.status IN ('failed','interrupted')) AS has_failure
        FROM conversation c LEFT JOIN agent_run r ON r.conversation_id=c.id AND r.status IN ('queued','running')
        WHERE c.owner_id=?"""
            + clause
            + " ORDER BY c.updated_at DESC,c.id DESC LIMIT ?",
            *args,
            limit + 1,
        ).mappings()
    ]
    return {
        "items": items[:limit],
        "next_cursor": items[limit - 1]["id"] if len(items) > limit else None,
    }


def history(db: Connection, cid: str, cursor: int, limit: int, client_id: str | None) -> dict:
    items = [
        dict(r)
        for r in sql(
            db,
            """SELECT m.*,r.id AS run_id,r.status,r.error,r.partial_text,
        r.provider_mode,r.attempts,r.channel,r.provider_name,r.model_alias FROM message m JOIN agent_run r
        ON (m.id=r.input_message_id OR m.id=r.output_message_id)
        WHERE m.conversation_id=? AND m.ordinal<? AND (? IS NULL OR m.client_message_id=?)
        ORDER BY m.ordinal DESC LIMIT ?""",
            cid,
            cursor,
            client_id,
            client_id,
            limit + 1,
        ).mappings()
    ]
    from . import agent_tools, confirmations, ticket_tools
    from .devices import PROVIDER
    from .rag import project_mode

    for item in items:
        if item["model_alias"] == confirmations.MODEL:
            item["_confirmation"] = True
        if item["model_alias"] == agent_tools.MODEL:
            item["_assist"] = True
        if item.pop("model_alias") == ticket_tools.MODEL and item["provider_name"] == PROVIDER:
            item["_ticket"] = True
        name = item.pop("provider_name")
        if name == PROVIDER:
            item["channel"] = "agent"
        else:
            from .hybrid_contract import PROVIDER as HYBRID_PROVIDER
            from .hybrid_contract import STRATEGY

            if name == HYBRID_PROVIDER:
                item["hybrid"] = True
                item["retrieval_strategy"] = STRATEGY
            else:
                project_mode(item, name)
    return {
        "items": items[:limit][::-1],
        "next_cursor": items[limit - 1]["ordinal"] if len(items) > limit else None,
    }


def emit(db: Connection, rid: str, kind: str, **payload) -> None:
    seq = sql(
        db, "UPDATE agent_run SET last_seq=last_seq+1 WHERE id=? RETURNING last_seq", rid
    ).scalar_one()
    sql(
        db,
        "INSERT INTO run_event VALUES(?,?,?,?,?)",
        rid,
        seq,
        kind,
        json.dumps(payload, ensure_ascii=False),
        time.time(),
    )


def mode_conflict(db: Connection, mode: str) -> bool:
    return row(db, "SELECT 1 FROM agent_run WHERE provider_mode<>? LIMIT 1", mode) is not None


def check_run_limit(db, owner: str) -> None:
    count = sql(
        db,
        """SELECT count(*) FROM agent_run r JOIN conversation c ON r.conversation_id=c.id
                 WHERE c.owner_id=? AND r.created_at>?""",
        owner,
        time.time() - 60,
    ).scalar_one()
    if count >= 10:
        raise Problem(429, "RATE_LIMIT")


def enqueue(
    db: Connection,
    owner: str,
    cid: str,
    key: str,
    body: dict,
    identity: tuple,
    *,
    rag: RagConfig | None = None,
    session_hash: str = "",
    trace_ref: str | None = None,
) -> dict:
    conv = owned(db, cid, owner)
    if identity[0] == "disabled":
        raise Problem(503, "CONFIGURATION")
    if mode_conflict(db, identity[0]):
        raise Problem(409, "MODE_CONFLICT")
    scope = (owner, "message", cid, key)
    fp, hit = replay(db, scope, body)
    client = body["client_message_id"]
    text = body["text"]
    from . import agent_loop, agent_tools, device_agent, devices, ticket_tools
    from .hybrid_contract import PROVIDER as HYBRID_PROVIDER
    from .rag import NAMES, admission
    from .retrieval import channel as route

    explicit = body.get("mode") == "bailian"
    agent = body.get("mode") == "agent"
    hybrid = body.get("mode") == "hybrid"
    parent = body.get("reply_to_run_id")
    if parent and not agent:
        raise Problem(422, "INVALID_INPUT")
    channel = (
        "chat" if agent else "knowledge" if explicit or hybrid else route(text, body.get("mode"))
    )
    previous = row(
        db,
        """SELECT m.text,m.id,r.id AS rid,r.channel,r.provider_name,r.model_alias FROM message m JOIN agent_run r
        ON m.id=r.input_message_id WHERE m.conversation_id=? AND m.client_message_id=?""",
        cid,
        client,
    )
    if previous:
        if (
            (previous["provider_name"] == devices.PROVIDER) != agent
            or (previous["provider_name"] in NAMES.values()) != explicit
            or (previous["provider_name"] == HYBRID_PROVIDER) != hybrid
            or previous["text"] != text
            or (not hit and previous["channel"] != channel)
        ):
            raise Problem(409, "MESSAGE_CONFLICT")
        if previous["model_alias"] == agent_tools.MODEL:
            if agent_loop.turn(db, previous["rid"])["parent_run_id"] != parent:
                raise Problem(409, "MESSAGE_CONFLICT")
        elif parent:
            raise Problem(409, "MESSAGE_CONFLICT")
        mid, rid = previous["id"], previous["rid"]
    else:
        if row(
            db,
            "SELECT 1 FROM agent_run WHERE conversation_id=? AND status IN ('queued','running')",
            cid,
        ):
            raise Problem(409, "BUSY")
        check_run_limit(db, owner)
        if channel == "knowledge" and identity[0] != "mock":
            raise Problem(503, "CONFIGURATION")
        if explicit:
            identity = admission(db, rag, body, owner, session_hash)
        mid, rid = uid(), uid()
        if agent:
            if identity[0] != "mock" or not session_hash:
                raise Problem(503, "CONFIGURATION")
            devices.employee(db, owner)
            identity = (
                "mock",
                devices.PROVIDER,
                agent_tools.MODEL
                if parent or agent_tools.intent(text)
                else ticket_tools.MODEL
                if ticket_tools.intent(text)
                else device_agent.MODEL,
                digest(f"{rid}:{session_hash}"),
            )
        elif hybrid:
            identity = (
                "mock",
                HYBRID_PROVIDER,
                "hybrid-v1",
                digest(f"{rid}:{session_hash}"),
            )
        n = sql(
            db, "SELECT coalesce(max(ordinal),0)+1 FROM message WHERE conversation_id=?", cid
        ).scalar_one()
        now = stamp()
        sql(db, "INSERT INTO message VALUES(?,?,?,'user',?,?,?)", mid, cid, n, text, client, now)
        title = " ".join(text.split())[:26] if n == 1 else conv["title"]
        sql(db, "UPDATE conversation SET title=?,updated_at=? WHERE id=?", title, now, cid)
        sql(
            db,
            """INSERT INTO agent_run(id,conversation_id,input_message_id,status,
            provider_mode,provider_name,model_alias,config_id,created_at,channel)
            VALUES(?,?,?,'queued',?,?,?,?,?,?)""",
            rid,
            cid,
            mid,
            *identity,
            time.time(),
            channel,
        )
        if agent and identity[2] == agent_tools.MODEL:
            agent_loop.create(db, rid, owner, cid, body, session_hash)
        emit(db, rid, "run.queued")
    if trace_ref:
        from .telemetry import bind

        bind(db, trace_ref, rid, "message", created=previous is None)
    if not hit:
        record(db, scope, fp, rid)
    return {
        "message_id": mid,
        "run_id": rid,
        "status": "queued",
        "events_url": f"/api/v1/runs/{rid}/events",
    }
