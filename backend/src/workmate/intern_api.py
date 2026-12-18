"""Optional V1.4 intern-agent demo routes. In-memory jobs only, no business writes."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from . import intern_retrieval
from .api import BASE, Body, Key
from .intern_embeddings import BailianEmbedding, EmbeddingPort, simulated_embedding_transport
from .intern_flow import Flow
from .intern_model import OpenAICompatibleToolModel, ToolModel, simulated_transport
from .policy_api import Owner, identity, material
from .policy_rules import verify
from .provider import MockProvider
from .store import Problem, digest, uid

TTL = 600
LIMIT = 32
ROOT = BASE + "/conversations/{cid}/policy-agent-runs"
LABEL = "制度分析助手（离线模拟）"


class Start(Body):
    question: str = Field(min_length=1, max_length=4000)


@dataclass
class Job:
    owner: Owner
    key: str
    deadline: float
    question: str
    flow: Flow
    task: asyncio.Task | None = None


@dataclass
class Pending:
    owner: Owner
    question: str
    future: asyncio.Future


def install_intern(
    app: FastAPI,
    *,
    embedder: EmbeddingPort | None = None,
    model: ToolModel | None = None,
    index: intern_retrieval.InternIndex | None = None,
) -> None:
    if (
        hasattr(app.state, "intern_jobs")
        or type(app.state.runner.provider) is not MockProvider
        or app.state.runner.rag is not None
    ):
        raise ValueError("offline only")
    try:
        import langgraph  # noqa: F401
        import qdrant_client  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("hybrid and policy dependency groups are required for V1.4") from exc

    embedder = embedder or BailianEmbedding(simulated_embedding_transport())
    index = index or intern_retrieval.InternIndex(embedder)
    model = model or OpenAICompatibleToolModel(simulated_transport())
    engine = app.state.engine
    jobs: dict[str, Job] = {}
    pending_starts: dict[tuple[str, str], Pending] = {}
    retired: set[str] = set()
    app.state.intern_jobs = jobs
    app.state.intern_embedder = embedder
    app.state.intern_index = index
    app.state.intern_model = model

    def expire(rid: str) -> None:
        job = jobs.pop(rid, None)
        if job and job.task and not job.task.done():
            job.task.cancel()

    def lookup(req: Request, cid: str, rid: str) -> Job:
        who = identity(engine, req, cid)
        job = jobs.get(rid)
        if not job or job.owner != who or time.monotonic() >= job.deadline:
            raise Problem(404, "NOT_FOUND")
        job.flow.read()
        return job

    @app.post(ROOT, status_code=202)
    async def begin(req: Request, cid: str, body: Start, key: Key):
        who = await run_in_threadpool(identity, engine, req, cid)
        for rid, job in list(jobs.items()):
            if time.monotonic() >= job.deadline:
                expire(rid)
            elif job.owner.session == who.session and job.key == key:
                if who != job.owner or body.question != job.question:
                    raise Problem(409, "KEY_CONFLICT")
                await run_in_threadpool(job.flow.read)
                return {"id": rid}
        marker = digest(who.session + ":" + key)
        pending_key = (who.session, key)
        pending = pending_starts.get(pending_key)
        if pending is not None:
            if who != pending.owner or body.question != pending.question:
                raise Problem(409, "KEY_CONFLICT")
            result, error = await asyncio.shield(pending.future)
            if error is not None:
                raise error
            return {"id": result}
        if marker in retired:
            raise Problem(409, "TASK_CLOSED")
        if len(jobs) + len(pending_starts) >= LIMIT or len(retired) + len(pending_starts) >= 1024:
            raise Problem(429, "LIMIT")
        pending = Pending(who, body.question, asyncio.get_running_loop().create_future())
        pending_starts[pending_key] = pending
        try:
            source = await run_in_threadpool(material, engine, who)
            rid = uid()

            def read():
                return material(engine, who, source)

            deadline = time.monotonic() + TTL
            flow = Flow(rid, read, engine, who, embedder, index, model, body.question)
            task = asyncio.create_task(flow.drive())
        except BaseException as exc:
            pending_starts.pop(pending_key, None)
            if not pending.future.done():
                pending.future.set_result(
                    (None, exc if isinstance(exc, Exception) else Problem(503, "START_CANCELLED"))
                )
            raise
        retired.add(marker)
        job = Job(who, key, deadline, body.question, flow, task=task)
        jobs[rid] = job
        asyncio.get_running_loop().call_later(TTL, expire, rid)
        pending_starts.pop(pending_key, None)
        if not pending.future.done():
            pending.future.set_result((rid, None))
        return {"id": rid}

    def verified(job: Job):
        if job.flow.status != "completed" or not job.flow.final_content:
            raise Problem(409, "NOT_READY")
        source = job.flow.read()
        from langchain_core.messages import AIMessage

        facts = verify(source, AIMessage(content=job.flow.final_content))
        return source, facts

    @app.get(ROOT + "/{rid}")
    def snapshot(req: Request, cid: str, rid: str):
        job = lookup(req, cid, rid)
        flow = job.flow
        embedding_usage = flow.embedding_usage
        if embedding_usage is None:
            embedding_note = "未提供 Embedding 用量（不填零）"
        elif not embedding_usage.get("usage_known"):
            embedding_note = "已发 Embedding 请求，但回包未提供完整用量（不填零）"
        elif embedding_usage["requests"] == 0:
            embedding_note = "未调用 Embedding（0 次请求）"
        else:
            embedding_note = "模拟 Embedding 响应 usage；不是真实计费"
        result = {
            "id": rid,
            "status": flow.status,
            "calls": flow.calls,
            "model_calls": flow.model_calls,
            "usage": flow.usage_summary(),
            "usage_note": "模拟回包 usage；不是真实计费"
            if flow.usage_summary() is not None
            else "未提供用量（不填零）",
            "embedding_usage": embedding_usage,
            "embedding_usage_note": embedding_note,
            "model": getattr(model, "label", "模拟模型"),
            "embedding": {
                "label": embedder.label,
                "dimension": embedder.dimension,
                "collection": intern_retrieval.COLLECTION,
                "strategy": intern_retrieval.STRATEGY,
            },
            "retrieval": flow.retrieval,
            "elapsed_ms": round(sum(step["elapsed_ms"] for step in flow.trace), 2),
        }
        if flow.status == "completed":
            source, facts = verified(job)
            result.update(
                revision=source.revision,
                sha=source.sha,
                facts=facts,
                format=source.format,
            )
        elif flow.status == "stopped":
            result["reason"] = flow.refusal or "stopped"
        return result

    @app.get(ROOT + "/{rid}/source/{ordinal}")
    def locate(req: Request, cid: str, rid: str, ordinal: int):
        source, facts = verified(lookup(req, cid, rid))
        if not 0 <= ordinal < len(facts):
            raise Problem(404, "NOT_FOUND")
        fact = facts[ordinal]
        left, right = source.spans[fact["ordinal"] - 1]
        return {
            "before": source.text[left : fact["start"]],
            "quote": fact["quote"],
            "after": source.text[fact["end"] : right],
            "format": source.format,
            "normalized": {"start": fact["start"], "end": fact["end"]},
            "location": fact.get("location"),
        }

    @app.get(ROOT + "/{rid}/events")
    async def events(req: Request, cid: str, rid: str):
        job = lookup(req, cid, rid)
        last = req.headers.get("last-event-id", "0")
        if (
            not last.isascii()
            or not last.isdecimal()
            or len(last) > 3
            or int(last) > len(job.flow.trace)
        ):
            raise Problem(422, "INVALID_INPUT")

        async def stream():
            cursor = int(last)
            while True:
                try:
                    lookup(req, cid, rid)
                except Problem:
                    return
                flow = job.flow
                while cursor < len(flow.trace):
                    event = flow.trace[cursor]
                    cursor += 1
                    yield f"id: {cursor}\ndata: {json.dumps(event)}\n\n"
                if flow.status != "running":
                    yield f"event: settled\ndata: {json.dumps({'status': flow.status})}\n\n"
                    return
                await asyncio.sleep(0.04)

        return StreamingResponse(stream(), media_type="text/event-stream")
