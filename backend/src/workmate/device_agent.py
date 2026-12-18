"""One simulated tool proposal, one local read and one checked final response."""

import asyncio
import json
import re
import time
from collections.abc import Callable

from sqlalchemy import Connection, Engine

from . import devices, ticket_tools
from .db import transaction
from .provider import Failure
from .store import Problem, emit, row, sql, stamp

MODEL = "mock-device-v1"
LIMIT = 5.0


def supported(question: str) -> bool:
    return (
        re.fullmatch(
            r"(?:请问|请)?(?:查询|查看|列出|查一下|看看)?(?:我名下|我的|本人名下|我)(?:有|的)?(?:哪些|什么|几台|多少台)?(?:在用的?|正在使用的?)?设备(?:有哪些|清单|列表|有几台|有多少台)?[?？。]?",
            question,
        )
        is not None
    )


async def simulate(question: str, observation: str | None) -> dict:
    """A deterministic local model port. It has no access to identity or the database."""
    if observation is None:
        if call := ticket_tools.intent(question):
            return call
        if not supported(question):
            return {"kind": "unsupported"}
        return {"kind": "tool_call", "name": devices.TOOL, "arguments": {}}
    return {"kind": "final", "text": render(observation)}


def render(observation: str) -> str:
    data = json.loads(observation)
    return ticket_tools.render(data) if isinstance(data, dict) else devices.render(data)


def require(condition: object, code: str = "agent_rejected") -> None:
    if not condition:
        raise Failure(code)


async def answer(
    engine: Engine, rid: str, cancel: asyncio.Event, finish: Callable, timeout: float
) -> None:
    budget = min(timeout, LIMIT)
    deadline = time.monotonic() + budget

    def active() -> None:
        require(not cancel.is_set(), "cancelled")
        require(time.monotonic() < deadline, "timeout")

    def current(db: Connection, attempt: int, status: str = "running") -> tuple[str, str]:
        active()
        run = row(
            db,
            """SELECT c.owner_id,m.text,r.config_id,r.model_alias FROM agent_run r
            JOIN conversation c ON c.id=r.conversation_id
            JOIN message m ON m.id=r.input_message_id AND m.conversation_id=c.id AND m.role='user'
            WHERE r.id=? AND r.status=? AND r.provider_name=? AND r.model_alias IN (?,?)
            AND r.provider_mode='mock' AND r.channel='chat' AND r.attempts=?""",
            rid,
            status,
            devices.PROVIDER,
            MODEL,
            ticket_tools.MODEL,
            attempt,
        )
        require(run)
        owner = run["owner_id"]
        devices.employee(db, owner)
        require(devices.valid_session(db, owner, run["config_id"], rid), "agent_expired")
        require(
            run["model_alias"]
            == (ticket_tools.MODEL if ticket_tools.intent(run["text"]) else MODEL)
        )
        return owner, run["text"]

    def prepare() -> tuple[str, str]:
        with transaction(engine, True) as db:
            source = current(db, 0)
            emit(db, rid, "agent.proposing")
            return source

    def read(db: Connection) -> str:
        if ticket:
            return ticket_tools.observe(db, source[0], ticket)
        return devices.observation(devices.list_my_devices(db, source[0]))

    def invoke() -> str:
        with transaction(engine, True) as db:
            require(current(db, 0) == source)
            result = read(db)
            require(current(db, 0) == source)
            require(
                sql(
                    db,
                    "UPDATE agent_run SET attempts=1 WHERE id=? AND attempts=0 AND status='running'",
                    rid,
                ).rowcount
                == 1
            )
            require(
                sql(
                    db,
                    f"INSERT INTO {table} VALUES(?,?,?,?,?)",
                    rid,
                    tool,
                    source[0],
                    stamp(),
                    result,
                ).rowcount
                == 1
            )
            emit(db, rid, "agent.observed", tool=tool)
            active()
            return result

    def commit() -> None:
        with transaction(engine, True) as db:
            require(current(db, 1) == source)
            require(read(db) == observed, "agent_changed")
            receipt = row(
                db,
                f"SELECT observation FROM {table} WHERE tool_name=? AND run_id=? AND owner_id=?",
                tool,
                rid,
                source[0],
            )
            require(receipt and receipt["observation"] == observed)
            text = render(observed)
            require(type(final) is dict and final == {"kind": "final", "text": text})
            require(current(db, 1) == source)
            require(finish(db, rid, "stop", verified=text))
            require(current(db, 1, "completed") == source)
            if ticket:
                require(read(db) == observed, "agent_changed")
            active()

    try:
        async with asyncio.timeout(budget):
            source = await asyncio.to_thread(prepare)
            question = source[1]
            ticket = ticket_tools.intent(question)
            tool = ticket["name"] if ticket else devices.TOOL
            table = "ticket_call" if ticket else "device_call"
            expected = ticket or {"kind": "tool_call", "name": tool, "arguments": {}}
            proposal = await simulate(question, None)
            require(ticket or supported(question), "agent_unsupported")
            require(
                type(proposal) is dict
                and type(proposal.get("arguments")) is dict
                and all(type(v) is str for v in proposal["arguments"].values())
                and proposal == expected
            )
            observed = await asyncio.to_thread(invoke)
            active()
            final = await simulate(question, observed)
            await asyncio.to_thread(commit)
    except TimeoutError:
        raise Failure("timeout") from None
    except Problem:
        raise Failure("agent_rejected") from None
