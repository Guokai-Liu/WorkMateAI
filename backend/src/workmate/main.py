import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from . import agent_loop
from .api import BASE, install
from .cleanup import Incomplete, sweep
from .db import connect, database_path, transaction
from .document_api import install_documents
from .events import install_events
from .indexing import expire_indexes, recover_indexes
from .lifecycle import install_lifecycle
from .provider import Disabled, MockProvider, Provider
from .publication import install_publication
from .rag import RagConfig
from .runner import Runner, recover


def configured() -> Provider:
    mode = os.getenv("WM_PROVIDER") or "mock"
    if mode == "mock":
        return MockProvider()
    return Disabled()


def create_app(
    path: Path | None = None, provider: Provider | None = None, *, rag: RagConfig | None = None
) -> FastAPI:
    logger = logging.getLogger("workmate")
    if not logger.handlers:
        logger.addHandler(logging.StreamHandler())
    logger.setLevel(logging.INFO)
    adapter = provider or configured()
    engine = connect(path or database_path(adapter.identity[0]))
    runner = Runner(engine, adapter, rag=rag)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.conflict = await asyncio.to_thread(recover, engine, adapter.identity)
        if not app.state.conflict:
            await asyncio.to_thread(recover_indexes, engine)
        stopping = asyncio.Event()

        async def reap() -> None:
            while not stopping.is_set():
                try:
                    await asyncio.wait_for(stopping.wait(), timeout=5)
                except TimeoutError:
                    try:
                        await asyncio.to_thread(agent_loop.expire, engine)
                        await asyncio.to_thread(expire_indexes, engine)
                        await asyncio.to_thread(sweep, engine)
                    except SQLAlchemyError, Incomplete:
                        logger.warning("index cleanup deferred")

        reaper = None if app.state.conflict else asyncio.create_task(reap())
        worker = asyncio.create_task(runner.run())
        app.state.worker = worker

        def observe(done: asyncio.Task) -> None:
            if not done.cancelled():
                done.exception()
                logger.error("dispatcher exited unexpectedly")

        worker.add_done_callback(observe)
        try:
            yield
        finally:
            stopping.set()
            worker.cancel()
            if reaper:
                await reaper
            await asyncio.gather(worker, return_exceptions=True)
            index = getattr(app.state, "hybrid_index", None)
            if index is not None:
                index.close()
            engine.dispose()

    app = FastAPI(title="WorkMate AI", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.engine = engine
    app.state.identity = adapter.identity
    app.state.runner = runner
    app.state.conflict = False
    app.state.worker = None
    install(app)
    install_events(app)
    install_documents(app)
    install_publication(app)
    install_lifecycle(app)

    @app.get(BASE + "/health")
    def health():
        try:
            with transaction(engine) as db:
                db.exec_driver_sql("SELECT 1 FROM agent_run LIMIT 1")
                db.exec_driver_sql("SELECT 1 FROM document_version LIMIT 1")
                db.exec_driver_sql("SELECT 1 FROM publication LIMIT 1")
                db.exec_driver_sql("SELECT 1 FROM cleanup_job LIMIT 1")
            ready = True
        except SQLAlchemyError:
            ready = False
        stopped = app.state.worker is not None and app.state.worker.done()
        healthy = ready and not (
            app.state.conflict or stopped or runner.queue_error or runner.pending
        )
        conflict_code = "CONFIGURATION" if adapter.identity[0] == "disabled" else "MODE_CONFLICT"
        return JSONResponse(
            {
                "status": "ok" if healthy else "degraded",
                "db": ready,
                **({"error": {"code": conflict_code}} if app.state.conflict else {}),
                **({"worker": "stopped"} if stopped else {}),
                **({"storage_pending": True} if runner.pending or runner.queue_error else {}),
                "provider_mode": adapter.identity[0],
            },
            status_code=200 if healthy else 503,
        )

    return app
