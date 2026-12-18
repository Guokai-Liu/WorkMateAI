"""Bounded mock planner. A turn persists only slots, hashes and safe step metadata."""

import asyncio
import copy
import json
import time
from collections.abc import Callable, Mapping
from datetime import datetime

from sqlalchemy import Connection, Engine

from . import agent_tools as tools
from . import devices
from .db import transaction
from .device_agent import require
from .provider import Failure, Request
from .store import Problem, digest, emit, row, sql

WAIT = 86400
TOOL_SECONDS = 5
STALE = "来源、权限或时效已变化，请重新发起查询。"
PLACEHOLDER = "此回答须经授权重新核验。"
TURN = """SELECT t.*,r.config_id,r.conversation_id,c.owner_id,r.status,r.output_message_id
FROM assistant_turn t JOIN agent_run r ON t.run_id=r.id
JOIN conversation c ON r.conversation_id=c.id WHERE t.run_id=? AND r.provider_name='DeviceAgent'
AND r.model_alias=? AND r.provider_mode='mock' AND r.channel='chat'"""


def encode(value: object) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def turn(db: Connection, rid: str) -> Mapping | None:
    return row(db, TURN, rid, tools.MODEL)


def expired(t: Mapping) -> bool:
    return t["phase"] == "waiting_input" and t["expires"] <= time.time()


def close_wait(db: Connection, rid: str, phase: str, error: str | None = None) -> bool:
    if sql(
        db, "UPDATE assistant_turn SET phase=? WHERE run_id=? AND phase='waiting_input'", phase, rid
    ).rowcount:
        emit(db, rid, "run." + phase, error=error)
        return True
    return False


def sweep(db: Connection, restart: bool = False) -> None:
    if row(db, "SELECT 1 FROM sqlite_master WHERE name='assistant_turn'"):
        for rid in (
            sql(
                db,
                "SELECT run_id FROM assistant_turn WHERE phase='waiting_input' AND (? OR expires<=?)",
                int(restart),
                time.time(),
            )
            .scalars()
            .all()
        ):
            close_wait(
                db,
                rid,
                "interrupted" if restart else "failed",
                "restart" if restart else "agent_expired",
            )


def expire(engine: Engine) -> None:
    with transaction(engine, True) as db:
        sweep(db)
        from . import confirmations

        confirmations.sweep(db)


def create(db: Connection, rid: str, owner: str, cid: str, body: dict, session: str) -> None:
    parent = body.get("reply_to_run_id")
    state = tools.intent(body["text"])
    root, depth = rid, 0
    if parent:
        p = turn(db, parent)
        if not p or p["owner_id"] != owner or p["conversation_id"] != cid:
            raise Problem(404, "NOT_FOUND")
        if (
            p["phase"] != "waiting_input"
            or expired(p)
            or p["config_id"] != digest(f"{parent}:{session}")
        ):
            raise Problem(409, "TASK_CLOSED")
        try:
            _, options, _ = verified(db, p)
        except Problem, Failure, ValueError, LookupError, TypeError:
            raise Problem(409, "TASK_CHANGED") from None
        if body["text"] not in options:
            raise Problem(422, "INVALID_INPUT")
        state = {**json.loads(p["context"]), **options[body["text"]]}
        root, depth = p["root"], p["depth"] + 1
        if (
            expired(p)
            or not sql(
                db,
                "UPDATE assistant_task SET replies=replies+1 WHERE root=? AND replies<3 AND elapsed<60 AND decisions<6",
                root,
            ).rowcount
            or not close_wait(db, parent, "completed")
        ):
            raise Problem(409, "TASK_CLOSED")
    else:
        sql(db, "INSERT INTO assistant_task(root) VALUES(?)", root)
    sql(
        db,
        "INSERT INTO assistant_turn(run_id,root,parent_run_id,depth,context) VALUES(?,?,?,?,?)",
        rid,
        root,
        parent,
        depth,
        encode(state),
    )


def steps(db: Connection, rid: str, after: int = 0) -> list[dict]:
    calls = sql(
        db,
        "SELECT step,tool_name,status,duration_ms,error_code FROM tool_call WHERE run_id=? AND step>? ORDER BY step",
        rid,
        after,
    ).mappings()
    summaries = {
        "ok": "已核验",
        "running": "查询中",
        "cancelled": "已停止",
        "failed": "查询失败",
        "interrupted": "已中断",
    }
    return [
        {
            "seq": c["step"],
            "tool_label": tools.LABELS[c["tool_name"]],
            "name": c["tool_name"],
            "status": c["status"],
            "duration_ms": c["duration_ms"],
            "safe_summary": summaries[c["status"]],
        }
        for c in calls
    ]


def restore(db: Connection, t: Mapping) -> dict:
    """Rebuild observations under current authority. No planner, reservations or writes."""
    owner = t["owner_id"]
    devices.employee(db, owner)
    facts = {}
    for c in sql(
        db,
        """SELECT a.context,k.* FROM assistant_turn a JOIN tool_call k ON k.run_id=a.run_id
          WHERE a.root=? AND a.depth<=? AND k.status='ok' ORDER BY k.step""",
        t["root"],
        t["depth"],
    ).mappings():
        name = c["tool_name"]
        action = next(
            (a for a in tools.candidates(json.loads(c["context"]), facts) if a.get("name") == name),
            None,
        )
        require(action and digest(encode(action["arguments"])) == c["args_digest"], "agent_changed")
        value = tools.read(db, owner, name, action["arguments"])
        require(digest(encode(value)) == c["result_digest"], "agent_changed")
        facts[name] = value
    return facts


def presentation(t: Mapping, action: dict, facts: dict) -> tuple[str, dict, str]:
    state = json.loads(t["context"])
    code = action["code"]
    text = tools.render(code, state, facts)
    options = tools.options(code, facts)
    return text, options, digest(encode([t["context"], action, text, options]))


def verified(db: Connection, t: Mapping) -> tuple[str, dict, float | None]:
    facts = restore(db, t)
    actions = tools.candidates(json.loads(t["context"]), facts)
    require(len(actions) == 1 and actions[0].get("code") == t["outcome"])
    text, opts, seal = presentation(t, actions[0], facts)
    require(t["seal"] == seal)
    limits = [
        datetime.fromisoformat(v["expires_at"]).timestamp()
        for v in facts.values()
        if isinstance(v, dict) and v.get("expires_at")
    ]
    if t["phase"] == "waiting_input":
        limits.append(t["expires"])
    return text, opts, min(limits, default=None)


def project(db: Connection, owner: str, item: dict, session: str) -> None:
    rid = item["run_id"]
    t = turn(db, rid)
    item["partial_text"] = ""
    if not t or t["owner_id"] != owner:
        raise Problem(404, "NOT_FOUND")
    if t["phase"] != "active":
        item["status"] = "failed" if expired(t) else t["phase"]
        if t["status"] == "completed" and item["status"] in ("failed", "interrupted", "cancelled"):
            item["error"] = {
                "failed": "agent_expired",
                "interrupted": "restart",
                "cancelled": "cancelled",
            }[item["status"]]
    if item["role"] != "assistant":
        return
    item["text"] = {
        "cancelled": "已取消本次排查。",
        "interrupted": "本次排查已中断。",
        "failed": "本次追问已失效。",
    }.get(item["status"], STALE)
    item["steps"] = steps(db, rid)
    if item["status"] not in ("waiting_input", "completed") or t["output_message_id"] != item["id"]:
        return
    try:
        text, opts, until = verified(db, t)
        if until:
            item["valid_until"] = until
        if expired(t) or (until and time.time() >= until):
            return
        item["text"] = text
        if (
            t["phase"] == "completed"
            and t["outcome"] in ("check", "feedback")
            and digest(f"{rid}:{session}") == t["config_id"]
            and row(db, "SELECT 1 FROM sqlite_master WHERE name='confirmation'")
            and not row(db, "SELECT 1 FROM confirmation WHERE source_run_id=?", rid)
        ):
            from . import confirmations

            if action := confirmations.proposal(t, restore(db, t)):
                item["proposal"] = action
        if item["status"] == "waiting_input":
            if digest(f"{rid}:{session}") == t["config_id"]:
                item["choices"] = list(opts)
            else:
                item["text"] = STALE
    except Failure, Problem, ValueError, LookupError, TypeError:
        item["text"] = STALE


def snapshot(db: Connection, data: dict) -> None:
    t = turn(db, data["id"])
    if not t:
        raise Problem(404, "NOT_FOUND")
    if t["phase"] != "active":
        data["status"] = t["phase"]
    if expired(t):
        data["status"] = "failed"
    if t["status"] == "completed" and data["status"] in ("failed", "cancelled", "interrupted"):
        data.update(
            output_message_id=None,
            error={"failed": "agent_expired", "interrupted": "restart", "cancelled": "cancelled"}[
                data["status"]
            ],
        )
    data.update(
        parent_run_id=t["parent_run_id"],
        root=t["root"],
        budget=dict(
            row(
                db,
                "SELECT decisions,attempts,replies,elapsed FROM assistant_task WHERE root=?",
                t["root"],
            )
        ),
    )


async def propose(state: dict, facts: dict) -> dict:
    """Replaceable offline proposal port. Receives copied structured slots, no DB handle."""
    return tools.candidates(state, facts)[0]


def observe(db: Connection, owner: str, action: dict) -> dict | list:
    return tools.read(db, owner, action["name"], action["arguments"])


async def answer(
    engine: Engine, rid: str, cancel: asyncio.Event, finish: Callable, req: Request
) -> None:
    start = time.monotonic()
    deadline = start + min(req.total_timeout, 60)

    def live():
        require(not cancel.is_set(), "cancelled")
        require(time.monotonic() < deadline, "timeout")

    def current(db):
        live()
        t = turn(db, rid)
        require(t and t["status"] == "running" and t["phase"] == "active")
        devices.employee(db, t["owner_id"])
        require(devices.valid_session(db, t["owner_id"], t["config_id"], rid), "agent_expired")
        return t

    def prepare():
        nonlocal deadline
        with transaction(engine, True) as db:
            t = current(db)
            task = row(db, "SELECT * FROM assistant_task WHERE root=?", t["root"])
            deadline = start + min(req.total_timeout, 60 - task["elapsed"])
            facts = restore(db, t)
            state = json.loads(t["context"])
            actions = tools.candidates(state, facts)
            # Selecting an object is mandatory and never delegated to the planner.
            choose = actions[0].get("code") == "pick_device"
            if not choose:
                require(
                    sql(
                        db,
                        "UPDATE assistant_task SET decisions=decisions+1 WHERE root=? AND decisions<6",
                        t["root"],
                    ).rowcount,
                    "agent_limit",
                )
                emit(db, rid, "agent.proposing")
            current(db)
            return state, facts, actions, choose

    def recheck(db):
        t = current(db)
        require(restore(db, t) == facts and json.loads(t["context"]) == state, "agent_changed")
        current(db)
        return t

    def reserve():
        with transaction(engine, True) as db:
            t = recheck(db)
            rec = row(
                db,
                "UPDATE assistant_task SET attempts=attempts+1 WHERE root=? AND attempts<8 RETURNING attempts",
                t["root"],
            )
            require(rec, "agent_limit")
            step = rec["attempts"]
            sql(db, "UPDATE agent_run SET attempts=attempts+1 WHERE id=?", rid)
            sql(
                db,
                "INSERT INTO tool_call(run_id,step,tool_name,args_digest,status) VALUES(?,?,?,?,'running')",
                rid,
                step,
                action["name"],
                digest(encode(action["arguments"])),
            )
            emit(db, rid, "tool.started", step=step, tool=action["name"])
            live()
            return step

    def invoke():
        with transaction(engine) as db:
            t = recheck(db)
            require(time.monotonic() < tool_deadline, "timeout")
            return observe(db, t["owner_id"], copy.deepcopy(action))

    def receipt(value):
        with transaction(engine, True) as db:
            t = recheck(db)
            require(
                sql(
                    db,
                    "UPDATE tool_call SET status='ok',duration_ms=?,result_digest=? WHERE run_id=? AND step=? AND status='running'",
                    int((time.monotonic() - began) * 1000),
                    digest(encode(value)),
                    rid,
                    step,
                ).rowcount
            )
            require(
                encode(restore(db, t)) == encode({**facts, action["name"]: value}), "agent_changed"
            )
            emit(db, rid, "tool.finished", step=step, tool=action["name"])
            current(db)
            require(time.monotonic() < tool_deadline, "timeout")

    def commit():
        with transaction(engine, True) as db:
            t = recheck(db)
            waiting = action["kind"] == "ask"
            if waiting:
                require(
                    row(
                        db,
                        "SELECT 1 FROM assistant_task WHERE root=? AND replies<3 AND decisions<6",
                        t["root"],
                    ),
                    "agent_limit",
                )
            _, _, seal = presentation(t, action, facts)
            sql(
                db,
                "UPDATE assistant_turn SET phase=?,outcome=?,expires=?,seal=? WHERE run_id=?",
                "waiting_input" if waiting else "completed",
                action["code"],
                time.time() + WAIT if waiting else None,
                seal,
                rid,
            )
            require(finish(db, rid, "stop", verified=PLACEHOLDER, waiting=waiting))
            verified(db, turn(db, rid))
            require(devices.valid_session(db, t["owner_id"], t["config_id"], rid), "agent_expired")
            sql(
                db,
                "UPDATE assistant_task SET elapsed=elapsed+? WHERE root=?",
                time.monotonic() - start,
                t["root"],
            )
            live()

    try:
        while True:
            state, facts, actions, choose = await asyncio.to_thread(prepare)
            live()
            if choose:
                action = actions[0]
            else:
                until = min(deadline, time.monotonic() + min(req.timeout, 30))
                async with asyncio.timeout(until - time.monotonic()):
                    proposal = await propose(copy.deepcopy(state), copy.deepcopy(facts))
                require(time.monotonic() < until, "timeout")
                require(type(proposal) is dict and proposal in actions)
                if proposal["kind"] == "tool_call":
                    require(
                        type(proposal["arguments"]) is dict
                        and all(type(v) is str for v in proposal["arguments"].values())
                    )
                action = actions[actions.index(proposal)]
            if action["kind"] != "tool_call":
                await asyncio.to_thread(commit)
                return
            require(action["name"] not in facts)
            require(tools.accepts(action["name"], action["arguments"]))
            step = await asyncio.to_thread(reserve)
            began = time.monotonic()
            tool_deadline = min(deadline, began + TOOL_SECONDS)
            async with asyncio.timeout(tool_deadline - began):
                try:
                    result = await asyncio.to_thread(invoke)
                except TimeoutError:
                    raise
                except OSError, RuntimeError:
                    raise Failure("agent_unavailable") from None
            await asyncio.to_thread(receipt, result)
    except TimeoutError:
        raise Failure("timeout") from None
    except Problem:
        raise Failure("agent_rejected") from None
