"""Orphaned index writes and upgrades of published synthetic 004 databases."""

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from alembic import command
from alembic.config import Config
from conftest import login
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from test_document_api import REV, UPGRADED, post, versions
from test_index_guards import FIELDS, orphan, published, rewrite, snapshot
from test_publication import build, confirm, endpoint, facts, preview

from workmate import indexing
from workmate.db import transaction
from workmate.store import sql


def migration(tmp_path):
    cfg = Config("alembic.ini")
    cfg.attributes["database"] = tmp_path / "test.db"
    return cfg


def check_schema(engine, expected):
    with transaction(engine) as db:
        assert sql(db, "SELECT version_num FROM alembic_version").scalar() == expected
        guard = sql(
            db,
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='freeze_published_document'",
        ).first()
        assert bool(guard) == (expected == "005")


@pytest.mark.parametrize("name", FIELDS)
def test_inconsistent_004_refused(app, tmp_path, name):
    cfg = migration(tmp_path)
    engine = app.state.engine
    command.downgrade(cfg, "004")
    _, _, two, _, _ = published(app)
    with transaction(engine, True) as db:
        rewrite(db, "replace", name, two)
    old = snapshot(engine)
    with pytest.raises(RuntimeError, match="reconcile"):
        command.upgrade(cfg, "head")
    assert snapshot(engine) == old
    check_schema(engine, "004")


def test_004_published_upgrade_and_append(app, tmp_path):
    engine = app.state.engine
    cfg = migration(tmp_path)
    command.downgrade(cfg, "004")
    it, one, two, body, receipt = published(app)
    path = endpoint(one)
    before = snapshot(engine)
    for _ in range(2):
        command.upgrade(cfg, "005")
        check_schema(engine, "005")
        assert snapshot(engine) == before
    with pytest.raises(RuntimeError, match="backup"):
        command.downgrade(cfg, "004")
    check_schema(engine, "005")
    with pytest.raises(IntegrityError, match="already published"), transaction(engine, True) as db:
        rewrite(db, "replace", "scope", two)
    assert snapshot(engine) == before
    added = post(it, versions(one), dict(REV, expected_version=3), UPGRADED, key="append")
    assert (
        added.status_code == 201 and added.json()["version"] == 4 and added.json()["revision"] == 3
    )
    assert preview(it, path)["publication"]["effective"]
    assert confirm(it, path, body).json() == receipt
    assert facts(app) == ((4, one["version_id"]), [(1, "ready")], 4, 1)


def test_orphan_lock_and_lifespan_cleanup(app):
    # A stuck writer prevents cleanup. No read can declare failure before commit.
    engine = app.state.engine
    with login(app, "it_north") as it:
        one = post(it).json()
        path = endpoint(one)
        orphan(app, it, one)
        with transaction(engine, True):
            assert build(it, path).status_code == 503
            assert preview(it, path)["index"]["status"] == "indexing"
            assert facts(app)[1:] == ([(1, "indexing")], 0, 0)
        deadline = time.monotonic() + 13
        while facts(app)[1] == [(1, "indexing")] and time.monotonic() < deadline:
            time.sleep(0.05)
        assert facts(app)[1:] == ([(1, "failed")], 0, 0)
        assert preview(it, path)["index"]["error"] == "INTERRUPTED"
        assert build(it, path).json()["error"]["code"] == "INTERRUPTED"


def test_late_builder_after_new_key_and_publication(app, monkeypatch):
    it, one, _, body, receipt = published(app)
    path = endpoint(one)
    engine = app.state.engine
    other = login(app, "it_north")
    reached, release = Event(), Event()
    prepare = indexing.prepare

    def delayed(*args):
        entries = prepare(*args)
        if not reached.is_set():
            reached.set()
            assert release.wait(8)
        return entries

    monkeypatch.setattr(indexing, "prepare", delayed)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(build, it, path, 3, "late")
        try:
            assert reached.wait(5)
            with transaction(engine, True) as db:
                sql(db, "UPDATE index_generation SET started=0 WHERE generation=2")
            assert build(other, path, 3, "new").json()["generation"] == 3
            assert build(other, path, 3, "late").json()["error"]["code"] == "INTERRUPTED"
            before = snapshot(engine)
        finally:
            release.set()
        assert pending.result().json()["error"]["code"] == "INTERRUPTED"
    assert snapshot(engine) == before
    assert facts(app) == ((3, one["version_id"]), [(1, "ready"), (2, "failed"), (3, "ready")], 8, 1)
    assert confirm(it, path, body).json() == receipt
    view = preview(it, path)
    assert view["publication"]["generation"] == 1 and view["publication"]["effective"]
    assert not view["review"]


def test_expired_rebuild_keeps_publication(app):
    it, one, _, body, receipt = published(app)
    engine = app.state.engine
    path = endpoint(one)

    def expire(conn, cursor, statement, *_):
        if "INSERT INTO index_entry" in statement:
            cursor.connection.execute("UPDATE index_generation SET started=0 WHERE generation=2")

    event.listen(engine, "after_cursor_execute", expire)
    try:
        assert build(it, path, 3, "rebuild").json()["error"]["code"] == "INTERRUPTED"
    finally:
        event.remove(engine, "after_cursor_execute", expire)
    assert facts(app) == ((3, one["version_id"]), [(1, "ready"), (2, "failed")], 4, 1)
    view = preview(it, path)
    assert view["index"]["error"] == "INTERRUPTED" and view["publication"]["effective"]
    assert view["publication"]["generation"] == 1 and confirm(it, path, body).json() == receipt
