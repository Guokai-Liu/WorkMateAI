import struct
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from alembic import command
from conftest import login
from test_document_api import CREATE, RAW, SEEDS, UPGRADED, post
from test_index_guards import published
from test_index_recovery import migration
from test_publication import build, checked, confirm, endpoint

from workmate import retrieval as search
from workmate.db import transaction
from workmate.store import sql

QUESTION = "电脑用了三年就一定能换吗？"


def release(app, raw=RAW, scope="north", **meta):
    c = login(app, "it_" + scope)
    response = post(c, meta={**CREATE, "scope": scope, **meta}, raw=raw, key=uuid4().hex)
    assert response.status_code == 201
    receipt = response.json()
    path = endpoint(receipt)
    assert confirm(c, path, checked(c, path)).status_code == 201
    return receipt


def test_permission_before_scoring_and_published_generation(app, monkeypatch, caplog):
    it, first, second, *_ = published(app)
    assert build(it, endpoint(second), 3).status_code == 201
    assert build(it, endpoint(first), 3, "again").json()["generation"] == 2
    foreign = release(app, UPGRADED, "south")
    accessed = []
    original = search.passages

    def spy(db, src):
        accessed.append((src["id"], src["generation"]))
        return original(db, src)

    monkeypatch.setattr(search, "passages", spy)
    engine = app.state.engine
    for owner in ["it_north", "it_south", "unknown"]:
        assert search.retrieve(engine, owner, QUESTION).reason == "no_evidence"
    assert not accessed
    result = search.retrieve(engine, "lin", QUESTION, k=1)
    print(result)
    assert accessed == [(first["version_id"], 1)]
    assert result.reason == "ok" and len(result.hits) > 1
    assert all(h.vid == first["version_id"] and h.generation == 1 for h in result.hits)
    assert any("36 个日历月" in h.text for h in result.hits)
    assert any("本人领用并在用" in h.text and h.neighbor for h in result.hits)
    assert all("48 个日历月" not in h.text for h in result.hits)
    assert {h.vid for h in search.retrieve(engine, "chen", QUESTION).hits} == {
        foreign["version_id"]
    }
    assert "36 个日历月" not in caplog.text + repr(result)


def test_rank_ties_unique_and_budget(app):
    packed = struct.pack("<16d", 1, *([0] * 15))
    rows = [
        {"id": i, "vector": packed, "text_sha256": sha}
        for i, sha in [("z", "x"), ("a", "x"), ("b", "y")]
    ]
    query = (2.0,) + (0.0,) * 15
    assert [(s, c["id"]) for s, c in search.rank(rows, query, 2)] == [(1.0, "a"), (1.0, "b")]
    release(app)
    result = search.retrieve(app.state.engine, "lin", QUESTION, k=1, budget=16)
    assert result.reason == "insufficient" and not result.hits


def test_relevance_conflict_and_draft(app):
    engine = app.state.engine
    assert post(login(app, "it_north")).status_code == 201
    assert search.retrieve(engine, "lin", QUESTION).reason == "no_evidence"
    release(app, (SEEDS / "intranet.txt").read_bytes(), filename="内网.txt", category="guide")
    assert search.retrieve(engine, "lin", QUESTION).reason == "low_relevance"
    assert search.retrieve(engine, "lin", "内网无法访问怎么办").reason == "ok"
    release(app)
    release(app, UPGRADED)
    result = search.retrieve(engine, "lin", QUESTION)
    assert result.reason == "conflict" and not result.hits


@pytest.mark.parametrize("fault", ["scope", "withdrawn", "disabled", "profile", "missing"])
def test_filters(app, monkeypatch, fault):
    one = release(app)
    engine = app.state.engine
    if fault == "profile":
        monkeypatch.setitem(search.index_state.PROFILE, "dimension", 32)
    elif fault == "missing":
        source = search.indexing.source

        def broken(*args):
            raw, chunks = source(*args)
            return raw, chunks[:-1]

        monkeypatch.setattr(search.indexing, "source", broken)
    else:
        with transaction(engine, True) as db:
            if fault == "scope":
                sql(db, "DELETE FROM read_scope WHERE employee_id='lin'")
            elif fault == "disabled":
                sql(db, "UPDATE employee SET active=0 WHERE id='lin'")
            else:
                sql(db, "INSERT INTO withdrawn_version VALUES(?)", one["version_id"])
    result = search.retrieve(engine, "lin", QUESTION)
    assert not result.hits and result.reason == (
        "unavailable" if fault == "missing" else "no_evidence"
    )


def test_window(app, monkeypatch):
    clock = ["2027-01-01T00:00:00Z"]
    monkeypatch.setattr(search.index_state, "utc_now", lambda: clock[0])
    release(app, effective_from=clock[0], effective_to="2027-01-02T00:00:00Z")
    assert search.retrieve(app.state.engine, "lin", QUESTION).hits
    for clock[0] in ("2026-12-31T23:59:59Z", "2027-01-02T00:00:00Z"):
        assert not search.retrieve(app.state.engine, "lin", QUESTION).hits


def test_concurrent_scope_change(app, monkeypatch):
    release(app)
    reached, go = Event(), Event()
    rank = search.rank

    def waiting(*args):
        reached.set()
        assert go.wait(5)
        return rank(*args)

    monkeypatch.setattr(search, "rank", waiting)
    engine = app.state.engine
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(search.retrieve, engine, "lin", QUESTION)
        try:
            assert reached.wait(4)
            with transaction(engine, True) as db:
                sql(db, "DELETE FROM read_scope WHERE employee_id='lin'")
        finally:
            go.set()
        assert not job.result().hits


def test_read_policy_downgrade_guard(app, tmp_path):
    cfg = migration(tmp_path)
    with transaction(app.state.engine, True) as db:
        sql(db, "DELETE FROM read_scope WHERE employee_id='lin'")
    with pytest.raises(RuntimeError, match="backup"):
        command.downgrade(cfg, "005")
