import asyncio
import json
import time

from fastapi import FastAPI, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import SQLAlchemyError

from . import agent_loop, agent_tools, confirmations, devices
from .api import BASE, Key, auth, token
from .db import transaction, visible_read
from .runner import ACTIVE, finish
from .store import Problem, actor, record, replay, row, sql


def snapshot(db, rid: str, owner: str) -> dict:
    r = row(
        db,
        """SELECT r.* FROM agent_run r JOIN conversation c ON r.conversation_id=c.id
               WHERE r.id=? AND c.owner_id=?""",
        rid,
        owner,
    )
    if not r:
        raise Problem(404, "NOT_FOUND")
    data = dict(r, usage=json.loads(r["usage"] or "null"))
    from .devices import PROVIDER

    if r["provider_name"] == PROVIDER:
        data["channel"] = "agent"
        data["partial_text"] = ""
        data.pop("config_id")
        if r["model_alias"] == confirmations.MODEL:
            confirmations.snapshot(db, data)
        if r["model_alias"] == agent_tools.MODEL:
            agent_loop.snapshot(db, data)
    if r["channel"] == "knowledge":
        from .knowledge import visible
        from .rag import project_mode

        project_mode(data, r["provider_name"])

        data["partial_text"] = ""
        if r["output_message_id"] and visible(db, owner, r["output_message_id"]) is None:
            data["output_message_id"] = None
    return data


def batch(engine, cookie: str, rid: str, cursor: int):
    with visible_read(engine) as db:
        run = snapshot(db, rid, actor(db, cookie)["user_ref"])
        if cursor > run["last_seq"]:
            raise Problem(422, "BAD_CURSOR")
        rows = (
            sql(
                db,
                """SELECT * FROM run_event WHERE run_id=? AND seq>? AND created_at>=?
            ORDER BY seq LIMIT 64""",
                rid,
                cursor,
                time.time() - 86400,
            )
            .mappings()
            .all()
        )
        if cursor < run["last_seq"] and (not rows or rows[0]["seq"] != cursor + 1):
            raise Problem(410, "EXPIRED")
        if run["status"] != "waiting_confirmation" and run["model_alias"] == confirmations.MODEL:
            rows = [
                dict(
                    e,
                    kind="run.failed" if e["seq"] == run["last_seq"] else "agent.observed",
                    payload="{}",
                )
                if e["kind"] == "confirmation.required"
                else e
                for e in rows
            ]
        if run["status"] != "waiting_input":
            rows = [
                dict(e, kind="run.failed", payload='{"error":"agent_expired"}')
                if e["kind"] == "run.waiting_input"
                and run["status"] == "failed"
                and e["seq"] == run["last_seq"]
                else dict(e, kind="agent.observed", payload="{}")
                if e["kind"] == "run.waiting_input"
                else e
                for e in rows
            ]
        if run["channel"] == "knowledge" and not run["output_message_id"]:
            rows = [dict(e, payload="{}") if e["kind"] == "run.completed" else e for e in rows]
        return rows, run["status"] not in ACTIVE, run["last_seq"]


def install_events(app: FastAPI) -> None:
    engine = app.state.engine

    def check_worker(rid: str) -> None:
        if app.state.worker is not None and app.state.worker.done():
            raise Problem(503, "WORKER_STOPPED")
        if rid in app.state.runner.pending or app.state.runner.queue_error:
            raise Problem(503, "SETTLING")

    @app.get(BASE + "/runs/{rid}")
    def get_run(req: Request, rid: str):
        with visible_read(engine) as db:
            run = snapshot(db, rid, auth(db, req))
            if run["status"] in ACTIVE:
                check_worker(rid)
            return run

    @app.get(BASE + "/runs/{rid}/steps")
    def get_steps(req: Request, rid: str, after: int = Query(0, ge=0, le=2**62)):
        if set(req.query_params) - {"after"} or len(req.query_params.getlist("after")) > 1:
            raise Problem(422, "INVALID_INPUT")
        with visible_read(engine) as db:
            owner = auth(db, req)
            data = snapshot(db, rid, owner)
            devices.employee(db, owner)
            if data["channel"] != "agent":
                raise Problem(404, "NOT_FOUND")
            if data["model_alias"] == agent_tools.MODEL:
                return {"items": agent_loop.steps(db, rid, after)}
            for table in ("device_call", "ticket_call"):
                call = row(
                    db, f"SELECT tool_name FROM {table} WHERE run_id=? AND owner_id=?", rid, owner
                )
                if call and after < 1:
                    name = call["tool_name"]
                    return {
                        "items": [
                            {
                                "seq": 1,
                                "name": name,
                                "tool_label": agent_tools.LABELS[name],
                                "status": "ok",
                                "safe_summary": "已调用",
                            }
                        ]
                    }
            return {"items": []}

    @app.post(BASE + "/runs/{rid}/cancel")
    async def cancel(req: Request, rid: str, key: Key):
        def stop():
            with transaction(engine, True) as db:
                owner = auth(db, req)
                run = snapshot(db, rid, owner)
                scope = (owner, "cancel", rid, key)
                fp, hit = replay(db, scope, {})
                if not hit:
                    if run["status"] == "waiting_input":
                        if not agent_loop.close_wait(db, rid, "cancelled", "cancelled"):
                            raise Problem(409, "FINISHED")
                    elif run["status"] != "cancelled" and not finish(db, rid, "cancelled"):
                        raise Problem(409, "FINISHED")
                    record(db, scope, fp, rid)

        await asyncio.to_thread(stop)
        app.state.runner.cancel(rid)
        return {"id": rid, "status": "cancelled"}

    @app.get(BASE + "/runs/{rid}/events")
    async def events(req: Request, rid: str, after: int = Query(0, ge=0)):
        header = req.headers.get("Last-Event-ID")
        if header is not None:
            if not header.isdecimal() or len(header) > 18:
                raise Problem(422, "BAD_CURSOR")
            after = int(header)
        cookie = token(req)
        first = await asyncio.to_thread(batch, engine, cookie, rid, after)

        if not first[1]:
            check_worker(rid)

        async def generate():
            cursor = after
            last = time.monotonic()
            page = first
            while True:
                rows, final, latest = page
                for event in rows:
                    # A terminal event can sit behind earlier frames during a switch.
                    if event["kind"] == "run.completed":
                        try:
                            fresh, _, _ = await asyncio.to_thread(
                                batch, engine, cookie, rid, cursor
                            )
                            event = fresh[0]
                        except Problem, SQLAlchemyError, IndexError:
                            return
                    cursor = event["seq"]
                    data = json.dumps(
                        {
                            "seq": cursor,
                            "kind": event["kind"],
                            "payload": json.loads(event["payload"]),
                            "run_id": rid,
                        },
                        ensure_ascii=False,
                    )
                    yield f"id: {cursor}\nevent: {event['kind']}\ndata: {data}\n\n"
                    last = time.monotonic()
                if final and cursor >= latest:
                    return
                if time.monotonic() - last >= 15:
                    yield ": pulse\n\n"
                    last = time.monotonic()
                if cursor >= latest:
                    await asyncio.sleep(0.06)
                try:
                    check_worker(rid)
                    page = await asyncio.to_thread(batch, engine, cookie, rid, cursor)
                except Problem, SQLAlchemyError:
                    return

        return StreamingResponse(
            generate(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
        )
