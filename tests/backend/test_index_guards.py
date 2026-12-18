"""Regression checks at SQLite write and commit boundaries, with real HTTP handlers."""

import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Event
from types import SimpleNamespace

import pytest
from conftest import login
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from test_document_api import REV, TABLES, UPGRADED, post, versions
from test_publication import build, checked, confirm, endpoint, facts, preview

from workmate import index_state, indexing
from workmate.db import transaction
from workmate.document_store import Access
from workmate.store import sql


def observe(app, it, one, path, label, start):
    view = preview(it, path)
    listing = it.get(versions(one))
    assert listing.status_code == 200
    item = listing.json()["items"][0]
    assert item["index"] == view["index"]
    rows = facts(app)
    print(
        label,
        round(time.monotonic() - start, 4),
        "GET",
        200,
        listing.status_code,
        view["index"],
        "review",
        bool(view["review"]),
        "publication",
        view["publication"],
        rows,
    )
    return view, rows


def timeline(app, monkeypatch, phase, elapsed, *, real=False):
    it = login(app, "it_north")
    reader = login(app, "it_north")
    one = post(it).json()
    path = endpoint(one)
    engine = app.state.engine
    clock = [1000.0]
    reached, release = Event(), Event()
    started = time.monotonic()
    if real:
        assert indexing.LEASE == 60
        prepare = indexing.prepare

        def delay(*args):
            entries = prepare(*args)
            time.sleep(max(0, started + 59.3 - time.monotonic()))
            return entries

        monkeypatch.setattr(indexing, "prepare", delay)
    else:
        fake = SimpleNamespace(time=lambda: clock[0])
        monkeypatch.setattr(indexing, "time", fake)
        monkeypatch.setattr(index_state, "time", fake, raising=False)

    def pause(conn, cursor, statement, *_):
        if marker in statement and not reached.is_set():
            print(phase, "paused", round(time.monotonic() - started, 4))
            reached.set()
            assert release.wait(10)

    hook, marker = {
        "insert": ("before_cursor_execute", "INSERT INTO index_entry"),
        "decision": (
            "before_cursor_execute",
            "UPDATE index_generation SET status='ready'",
        ),
        "commit": (
            "after_cursor_execute",
            "UPDATE index_generation SET status='ready'",
        ),
    }[phase]
    event.listen(engine, hook, pause)
    try:
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(build, it, path)
            try:
                assert reached.wait(70 if real else 5)
                if real:
                    time.sleep(max(0, started + elapsed - time.monotonic()))
                clock[0] += elapsed
                before, stored = observe(app, reader, one, path, "while waiting", started)
            finally:
                release.set()
            response = result.result(timeout=8)
    finally:
        event.remove(engine, hook, pause)
    print(
        "POST",
        response.status_code,
        response.json(),
        round(time.monotonic() - started, 4),
    )
    after, rows = observe(app, reader, one, path, "after release", started)
    replay = build(reader, path)
    print("replay", replay.status_code, replay.json())
    if after["review"]:
        publication = confirm(reader, path, dict(after["review"], confirm=True))
        print("explicit publish", publication.status_code, publication.json(), facts(app))
        assert publication.status_code == 201
    assert stored == ((1, None), [(1, "indexing")], 0, 0)
    assert before["index"]["status"] == "indexing" and before["index"]["error"] is None
    assert not before["review"] and not before["publication"]
    if phase == "commit" or elapsed < 60:
        assert (
            replay.status_code == response.status_code == 201 and replay.json() == response.json()
        )
        assert rows == ((1, None), [(1, "ready")], 4, 0) and after["review"]
        assert facts(app)[0] == (2, one["version_id"])
    else:
        assert replay.status_code == response.status_code == 409
        assert replay.json()["error"]["code"] == response.json()["error"]["code"] == "INTERRUPTED"
        assert not after["review"] and after["index"]["error"] == "INTERRUPTED"
        assert rows == ((1, None), [(1, "failed")], 0, 0) == facts(app)
        assert build(reader, path, key="takeover").json()["generation"] == 2
        assert build(reader, path).json()["error"]["code"] == "INTERRUPTED"
        observe(app, reader, one, path, "recovered", started)
        assert facts(app) == ((1, None), [(1, "failed"), (2, "ready")], 4, 0)


@pytest.mark.parametrize("phase", ["insert", "decision", "commit"])
@pytest.mark.parametrize("elapsed", [59.99, 60, 60.05])
def test_deadline(app, monkeypatch, phase, elapsed):
    timeline(app, monkeypatch, phase, elapsed)


def orphan(app, it, one, key="build", version=1):
    access = Access(it.cookies["wm_session"], it.headers["x-csrf-token"])
    gen, _ = indexing.reserve(app.state.engine, access, one["version_id"], key, version)
    with transaction(app.state.engine, True) as db:
        sql(db, "UPDATE index_generation SET started=0 WHERE generation=?", gen)


def test_same_key_persists_before_error(app):
    it = login(app, "it_north")
    one = post(it).json()
    path = endpoint(one)
    orphan(app, it, one)
    results = []
    for _ in range(2):
        result = build(it, path)
        assert result.status_code == 409 and result.json()["error"]["code"] == "INTERRUPTED"
        results.append(facts(app))
        print("same key", result.status_code, results[-1])
    assert results == [((1, None), [(1, "failed")], 0, 0)] * 2
    assert build(it, path, key="new").json()["generation"] == 2
    assert facts(app)[1:] == ([(1, "failed"), (2, "ready")], 4, 0)


FIELDS = {
    "clear": ("active_version_id", None),
    "switch": ("active_version_id", None),
    "scope": ("scope", "south"),
    "title": ("title", "更改"),
    "category": ("category", "guide"),
}
FROZEN = (*TABLES, "index_generation", "index_entry", "publication")


def snapshot(engine):
    with transaction(engine) as db:
        assert (
            sql(db, "PRAGMA foreign_keys").scalar()
            == sql(db, "PRAGMA recursive_triggers").scalar()
            == 1
        )
        assert sql(db, "PRAGMA integrity_check").scalar() == "ok"
        assert not sql(db, "PRAGMA foreign_key_check").all()
        return {t: sql(db, f"SELECT * FROM {t} ORDER BY rowid").all() for t in FROZEN}


def published(app):
    it = login(app, "it_north")
    one = post(it).json()
    two = post(it, versions(one), REV, UPGRADED).json()
    path = endpoint(one)
    body = checked(it, path, 2)
    receipt = confirm(it, path, body)
    assert receipt.status_code == 201
    return it, one, two, body, receipt.json()


def rewrite(db, op, name, two):
    if op == "delete":
        sql(db, "DELETE FROM document")
        return
    col, value = FIELDS[name]
    if name == "switch":
        value = two["version_id"]
    if op == "update":
        sql(db, f"UPDATE document SET {col}=?", value)
    else:
        row = dict(sql(db, "SELECT * FROM document").mappings().one())
        row[col] = value
        sql(
            db,
            f"INSERT OR REPLACE INTO document VALUES({','.join('?' for _ in row)})",
            *row.values(),
        )


@pytest.mark.parametrize(
    "op,name",
    [(op, n) for op in ("replace", "update") for n in FIELDS] + [("delete", "row")],
)
def test_published_row(app, op, name):
    it, one, two, body, receipt = published(app)
    path = endpoint(one)
    south, employee = login(app, "it_south"), login(app)
    engine = app.state.engine

    def read():
        return [c.get(path + "/chunks") for c in (it, south, employee)]

    before = snapshot(engine)
    old = read()
    blocked = False
    try:
        with transaction(engine, True) as db:
            assert (
                sql(db, "PRAGMA recursive_triggers").scalar()
                == sql(db, "PRAGMA foreign_keys").scalar()
                == 1
            )
            rewrite(db, op, name, two)
    except IntegrityError as exc:
        blocked = True
        print("blocked", exc.orig)
    after = snapshot(engine)
    new = read()
    for rows, results in [(before, old), (after, new)]:
        print(
            op,
            name,
            [r.status_code for r in results],
            [r.json().get("publication") for r in results],
            rows["document"],
            {t: (len(v), sha256(repr(v).encode()).hexdigest()) for t, v in rows.items()},
        )
    assert blocked and after == before
    assert [r.status_code for r in old] == [r.status_code for r in new] == [200, 404, 403]
    assert old[0].json() == new[0].json() and new[0].json()["publication"]["effective"]
    assert confirm(it, path, body).json() == receipt and snapshot(engine) == before
    assert facts(app) == ((3, one["version_id"]), [(1, "ready")], 4, 1)
