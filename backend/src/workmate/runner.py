import asyncio
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable
from contextlib import aclosing, suppress
from dataclasses import replace

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from . import agent_loop, agent_tools, device_agent, devices, hybrid_contract, telemetry
from . import rag as knowledge_rag
from .db import transaction
from .provider import AttemptState, Failure, Provider, Request, context
from .store import emit, mode_conflict, row, sql, stamp, uid

ACTIVE = ("queued", "running")
LOG = logging.getLogger("workmate")


def finish(
    db,
    rid: str,
    reason: str,
    usage: dict | None = None,
    *,
    verified: str | None = None,
    waiting: bool = False,
) -> bool:
    run = row(db, "SELECT * FROM agent_run WHERE id=?", rid)
    if not run or run["status"] not in ACTIVE:
        return False
    answer = (
        verified
        if run["channel"] == "knowledge" or run["provider_name"] == devices.PROVIDER
        else run["partial_text"]
    )
    if reason == "stop" and not (answer or "").strip():
        reason = "empty"
    status = {
        "stop": "completed",
        "cancelled": "cancelled",
        "restart": "interrupted",
        "orphan": "interrupted",
        "mode_changed": "interrupted",
    }.get(reason, "failed")
    out = None
    cid = run["conversation_id"]
    if status == "completed":
        out = uid()
        n = sql(
            db, "SELECT ordinal+1 FROM message WHERE id=?", run["input_message_id"]
        ).scalar_one()
        sql(
            db,
            "INSERT INTO message VALUES(?,?,?,'assistant',?,NULL,?)",
            out,
            cid,
            n,
            answer,
            stamp(),
        )
    error = None if out else reason
    changed = sql(
        db,
        """UPDATE agent_run SET status=?,output_message_id=?,error=?,usage=?,finish_reason=?,ended_at=?
       WHERE id=? AND status IN ('queued','running')""",
        status,
        out,
        error,
        json.dumps(usage),
        reason,
        time.time(),
        rid,
    )
    telemetry.flush(db, rid)
    if changed.rowcount != 1:
        raise RuntimeError("lost state transition")
    sql(db, "UPDATE conversation SET updated_at=? WHERE id=?", stamp(), cid)
    if run["model_alias"] == agent_tools.MODEL and status != "completed":
        sql(db, "UPDATE assistant_turn SET phase=? WHERE run_id=?", status, rid)
        sql(
            db,
            "UPDATE tool_call SET status=?,error_code=? WHERE run_id=? AND status='running'",
            status,
            error,
            rid,
        )
    emit(
        db,
        rid,
        "run.waiting_input" if waiting else "run." + status,
        error=error,
        output_message_id=out,
    )
    return True


def recover(engine: Engine, identity: tuple) -> bool:
    with transaction(engine, True) as db:
        agent_loop.sweep(db, True)
        conflict = mode_conflict(db, identity[0])
        rows = (
            sql(db, "SELECT * FROM agent_run WHERE status IN ('queued','running')").mappings().all()
        )
        for r in rows:
            old = tuple(
                r[k] for k in ("provider_mode", "provider_name", "model_alias", "config_id")
            )
            if conflict or old != identity or old[0] != "mock":
                finish(db, r["id"], "mode_changed")
            elif r["status"] == "running":
                finish(db, r["id"], "restart")
        if not conflict:
            sql(db, "DELETE FROM run_event WHERE created_at<?", time.time() - 86400)
        return conflict


def claim(
    engine: Engine,
    identity: tuple,
    rag: knowledge_rag.RagConfig | None = None,
    hybrid: bool = False,
):
    with transaction(engine, True) as db:
        r = row(
            db,
            """UPDATE agent_run SET status='running',started_at=? WHERE id=(
          SELECT id FROM agent_run WHERE status='queued' ORDER BY created_at LIMIT 1)
          AND status='queued' RETURNING *""",
            time.time(),
        )
        if not r:
            return None
        rid = r["id"]
        if r["provider_name"] == devices.PROVIDER:
            if (
                identity[0] != "mock"
                or r["provider_mode"] != "mock"
                or r["channel"] != "chat"
                or r["attempts"]
            ):
                finish(db, rid, "mode_changed")
                return None
            emit(db, rid, "run.started")
            return rid, []
        if r["provider_name"] in knowledge_rag.NAMES.values():
            if (
                not rag
                or r["provider_name"] != knowledge_rag.NAMES[rag.mode]
                or r["channel"] != "knowledge"
                or r["provider_mode"] != "mock"
                or r["attempts"]
            ):
                finish(db, rid, "mode_changed")
                return None
        elif r["provider_name"] == hybrid_contract.PROVIDER:
            if (
                not hybrid
                or identity[0] != "mock"
                or r["provider_mode"] != "mock"
                or r["channel"] != "knowledge"
                or r["attempts"]
            ):
                finish(db, rid, "mode_changed")
                return None
        elif (
            tuple(r[k] for k in ("provider_mode", "provider_name", "model_alias", "config_id"))
            != identity
        ):
            finish(db, rid, "mode_changed")
            return None
        emit(db, rid, "run.started")
        question = sql(
            db,
            "SELECT text FROM message WHERE id=? AND conversation_id=? AND role='user'",
            r["input_message_id"],
            r["conversation_id"],
        ).scalar_one_or_none()
        if question is None:
            finish(db, rid, "protocol")
            return None
        from .retrieval import channel, requires_evidence

        # Runs queued before 007 inherited the chat default. Reclassify before dispatch.
        if channel(question, r["channel"]) == "knowledge":
            if r["provider_mode"] != "mock":
                finish(db, rid, "configuration")
                return None
            if r["channel"] == "chat":
                sql(db, "UPDATE agent_run SET channel='knowledge' WHERE id=?", rid)
            return rid, [("user", question)]
        pairs = sql(
            db,
            """SELECT u.text,a.text FROM agent_run r JOIN message u ON r.input_message_id=u.id
            JOIN message a ON r.output_message_id=a.id WHERE r.conversation_id=? AND r.status='completed' AND r.channel='chat'
            AND r.provider_mode=? AND r.provider_name=? AND r.model_alias=? AND r.config_id=?
            AND u.conversation_id=r.conversation_id AND a.conversation_id=r.conversation_id
            AND u.role='user' AND a.role='assistant' AND a.ordinal=u.ordinal+1
            AND a.ordinal<(SELECT ordinal FROM message WHERE id=?)
            ORDER BY u.ordinal DESC LIMIT 375""",
            r["conversation_id"],
            *identity,
            r["input_message_id"],
        ).all()
        try:
            # Older builds may have misrouted policy turns into the chat channel.
            return rid, context(
                [pair for pair in pairs if not requires_evidence(pair[0])], question
            )
        except Failure as exc:
            finish(db, rid, exc.reason)
            return None


def append(engine: Engine, rid: str, text: str | None = None, attempt: int = 0) -> bool:
    with transaction(engine, True) as db:
        if text is None:
            return (
                sql(
                    db,
                    """UPDATE agent_run SET attempts=attempts+1 WHERE id=? AND status='running'
                    AND attempts=? AND partial_text=''""",
                    rid,
                    attempt - 1,
                ).rowcount
                == 1
            )
        if not sql(
            db,
            """UPDATE agent_run SET partial_text=partial_text||? WHERE id=? AND status='running'
                AND attempts=?""",
            text,
            rid,
            attempt,
        ).rowcount:
            return False
        emit(db, rid, "message.delta", text=text)
        return True


def running_ids(engine: Engine) -> set[str]:
    with transaction(engine) as db:
        return set(sql(db, "SELECT id FROM agent_run WHERE status='running'").scalars())


async def save_delta(engine: Engine, rid: str, text: str, attempt: int) -> bool:
    # Keep the executor future separate from the tasks cancelled during shutdown.
    # Each new cancellation can interrupt a shield wrapper, never the actual write.
    writer = asyncio.get_running_loop().run_in_executor(None, append, engine, rid, text, attempt)
    try:
        return await asyncio.shield(writer)
    except asyncio.CancelledError:
        while not writer.done():
            try:
                await asyncio.shield(writer)
            except asyncio.CancelledError:
                continue
            except SQLAlchemyError:
                break
        # Observe a raced failure without replacing the original cancellation.
        if not writer.cancelled():
            writer.exception()
        raise


class Runner:
    def __init__(
        self,
        engine: Engine,
        provider: Provider,
        *,
        rag: knowledge_rag.RagConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
    ):
        self.engine = engine
        self.provider = provider
        self.rag = rag if provider.identity[0] == "mock" else None
        self.hybrid = None
        self.clock, self.sleep, self.jitter = clock, sleep, jitter
        self.active: dict[str, tuple[asyncio.Task, asyncio.Event]] = {}
        self.wake = asyncio.Event()
        self.pending: set[str] = set()
        self.queue_error = False

    def cancel(self, rid: str) -> None:
        if rid in self.active:
            task, signal = self.active[rid]
            signal.set()
            task.cancel()
        self.wake.set()

    async def reconcile(self) -> None:
        # Only the single dispatcher can claim work. Never replay generation.
        running = await asyncio.to_thread(running_ids, self.engine)
        self.pending.intersection_update(running)
        for rid in running.difference(self.active):
            reason = "storage" if rid in self.pending else "orphan"
            try:
                await asyncio.to_thread(self.persist, rid, reason, None)
            except SQLAlchemyError:
                self.pending.add(rid)
            else:
                self.pending.discard(rid)

    async def run(self) -> None:
        try:
            while True:
                self.wake.clear()
                try:
                    await self.reconcile()
                    while len(self.active) < 4:
                        work = await asyncio.to_thread(
                            claim,
                            self.engine,
                            self.provider.identity,
                            self.rag,
                            self.hybrid is not None,
                        )
                        if not work:
                            break
                        rid, messages = work
                        signal = asyncio.Event()
                        task = asyncio.create_task(
                            self.execute(rid, Request(messages, self.provider.identity[2], signal))
                        )
                        self.active[rid] = (task, signal)
                        task.add_done_callback(lambda done, k=rid: self.remove(k, done))
                    self.queue_error = False
                except SQLAlchemyError:
                    if not self.queue_error:
                        LOG.warning("queue storage unavailable")
                    self.queue_error = True
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), 0.35)
        finally:
            jobs = list(self.active.values())
            for task, signal in jobs:
                signal.set()
                task.cancel()
            await asyncio.gather(*(j[0] for j in jobs), return_exceptions=True)

    def remove(self, rid: str, task: asyncio.Task) -> None:
        self.active.pop(rid, None)
        if not task.cancelled() and task.exception():
            LOG.error("run=%s unexpected executor exit", rid)
        self.wake.set()

    def persist(self, rid: str, reason: str, usage: dict | None) -> None:
        with transaction(self.engine, True) as db:
            finish(db, rid, reason, usage)

    async def settle(self, rid: str, reason: str, usage: dict | None) -> None:
        for outcome in (reason, reason, "storage"):
            try:
                await asyncio.to_thread(self.persist, rid, outcome, usage)
            except SQLAlchemyError:
                self.pending.add(rid)
                if outcome == "storage":
                    break
                await asyncio.sleep(0.05)
            else:
                self.pending.discard(rid)
                return
        LOG.warning("run=%s awaiting database recovery", rid)

    @telemetry.tracked
    async def execute(self, rid: str, req: Request) -> None:
        try:
            from . import knowledge

            channel, provider = await asyncio.to_thread(knowledge.route, self.engine, rid)
            if provider == devices.PROVIDER:

                def dynamic():
                    with transaction(self.engine) as db:
                        return (
                            row(db, "SELECT model_alias FROM agent_run WHERE id=?", rid)[
                                "model_alias"
                            ]
                            == agent_tools.MODEL
                        )

                if await asyncio.to_thread(dynamic):
                    await agent_loop.answer(self.engine, rid, req.cancel, finish, req)
                    return
                await device_agent.answer(
                    self.engine, rid, req.cancel, finish, min(req.timeout, req.total_timeout)
                )
                return
            if provider in knowledge_rag.NAMES.values():
                if self.rag is None or channel != "knowledge":
                    raise Failure("configuration")
                await knowledge_rag.answer(self.engine, rid, self.rag, req.cancel, finish)
                return
            if provider == hybrid_contract.PROVIDER:
                if self.hybrid is None or channel != "knowledge":
                    raise Failure("configuration")
                from . import hybrid

                await hybrid.answer(
                    self.engine,
                    rid,
                    self.hybrid,
                    req.cancel,
                    finish,
                    min(req.timeout, req.total_timeout),
                )
                return
            if channel == "knowledge":
                await knowledge.answer(
                    self.engine, rid, req.cancel, finish, min(req.timeout, req.total_timeout)
                )
                return
            reason, usage = await self.generate(rid, req)
        except SQLAlchemyError:
            reason, usage = "storage", None
        except Failure as exc:
            reason, usage = exc.reason, None
        except OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError:
            reason, usage = "protocol", None
        await self.settle(rid, reason, usage)

    async def generate(self, rid: str, req: Request) -> tuple[str, dict | None]:
        if req.model_alias != self.provider.identity[2]:
            raise Failure("configuration")
        req = req.bounded()
        deadline = self.clock() + req.total_timeout
        for attempt in (1, 2):
            if req.cancel.is_set() or self.clock() >= deadline:
                return ("cancelled" if req.cancel.is_set() else "timeout"), None
            if not await asyncio.to_thread(append, self.engine, rid, None, attempt):
                return "storage", None
            timeout = min(req.timeout, deadline - self.clock())
            if timeout <= 0 or req.cancel.is_set():
                return ("cancelled" if req.cancel.is_set() else "timeout"), None
            reason, usage, delay = "protocol", None, None
            state = AttemptState()
            current = replace(req, timeout=timeout, attempt_state=state)
            end = self.clock() + timeout
            began = time.monotonic()
            try:
                async with (
                    asyncio.timeout(timeout),
                    aclosing(self.provider.stream(current)) as stream,
                ):
                    async for part in stream:
                        if req.cancel.is_set():
                            return "cancelled", None
                        if part.usage is not None:
                            usage = part.usage
                        if part.generated or part.text:
                            state.retry_blocked = True
                        if part.text and not await save_delta(self.engine, rid, part.text, attempt):
                            return "storage", None
                        if part.finish:
                            reason = part.finish
                            break
                if self.clock() >= end:
                    reason = "timeout"
            except TimeoutError:
                reason = "timeout"
            except Failure as exc:
                reason, delay = exc.reason, exc.retry_after
            if req.cancel.is_set():
                return "cancelled", None
            # A deadline can interrupt error-body parsing before the SDK raises a status error.
            if state.failure is not None:
                reason, delay = state.failure.reason, state.failure.retry_after
            telemetry.observed("generation", began, reason, usage)
            if (
                state.retry_blocked
                or reason not in ("server", "timeout", "rate_limit", "network")
                or attempt == 2
            ):
                return reason, usage
            if delay is None:
                delay = 0.2 + 0.1 * self.jitter()
            if delay >= deadline - self.clock():
                return "retry_budget", usage
            await self.sleep(delay)
        raise RuntimeError("unreachable attempt")
