import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import URL, Connection, Engine, create_engine, event

ROOT = Path(__file__).resolve().parents[3]


def database_path(mode: str | None = None) -> Path:
    mode = mode or os.getenv("WM_PROVIDER") or "mock"
    filename = "chat.db" if mode == "mock" else "chat-real.db"
    return Path(os.getenv("WM_DB") or ROOT / "data/runtime" / filename).resolve()


def connect(path: Path) -> Engine:
    path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        URL.create("sqlite", database=str(path)),
        connect_args={
            "isolation_level": None,
            "autocommit": sqlite3.LEGACY_TRANSACTION_CONTROL,
            "check_same_thread": False,
        },
        hide_parameters=True,
    )

    @event.listens_for(engine, "connect")
    def configure(db, _):
        db.execute("PRAGMA foreign_keys=ON")
        # REPLACE fires the immutable tables' delete guards only with recursive triggers.
        db.execute("PRAGMA recursive_triggers=ON")
        if db.execute("PRAGMA recursive_triggers").fetchone() != (1,):
            raise RuntimeError("SQLite recursive triggers unavailable")
        db.execute("PRAGMA busy_timeout=5000")

    with engine.connect() as conn:
        if conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() != "wal":
            raise RuntimeError("WAL unavailable")
    return engine


@contextmanager
def transaction(engine: Engine, write: bool = False) -> Iterator[Connection]:
    # Explicit SQL BEGIN also covers reads in sqlite3 legacy mode.
    with engine.begin() as db:
        db.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db


@contextmanager
def visible_read(engine: Engine) -> Iterator[Connection]:
    """Discard a WAL read overtaken by a publication, withdrawal or grant change."""
    from .store import Problem, row, sql

    with transaction(engine) as db:
        clock = row(
            db, "SELECT 1 FROM sqlite_master WHERE type='table' AND name='visibility_clock'"
        )
        if clock:
            tick = sql(db, "SELECT tick FROM visibility_clock").scalar_one()
        yield db
    if clock:
        with transaction(engine) as db:
            if tick != sql(db, "SELECT tick FROM visibility_clock").scalar_one():
                raise Problem(404, "NOT_FOUND")
