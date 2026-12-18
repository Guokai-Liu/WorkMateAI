"""Real HTTP handlers, frozen synthetic sources, no external calls."""

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest
from alembic import command
from conftest import login
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from test_document_api import REV, ROOT, UPGRADED, post, versions
from test_index_guards import published
from test_index_recovery import migration
from test_knowledge import REF, RUN
from test_policy_intent import Spy
from test_publication import FROM, TO, build, checked, confirm, endpoint, preview
from test_reliability import execute, snap, start
from test_retrieval import QUESTION, release

from workmate import cleanup, evidence, index_state, indexing, knowledge
from workmate.db import transaction
from workmate.main import create_app
from workmate.store import sql


def path(one):
    return ROOT + "/" + one["document_id"]


def progress(c, one):
    r = c.get(path(one) + "/lifecycle")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    return r.json()


def review(c, one):
    impact = progress(c, one)["impact"]
    return {k: impact[k] for k in ("expected_version", "review_sha256")} | {"confirm": True}


def remove(c, one, body, key="withdraw", **headers):
    return c.request(
        "DELETE",
        path(one),
        json=body,
        headers={"Idempotency-Key": key, "If-Match": f'"{body["expected_version"]}"', **headers},
    )


def retry(c, one, batch, version, key="retry"):
    return c.post(
        path(one) + f"/cleanup/{batch}/retry",
        json={"confirm": True, "expected_version": version},
        headers={"Idempotency-Key": key},
    )


def prepare(app):
    c, one, two, old, ack = published(app)
    other = endpoint(two)
    assert build(c, other, 3).status_code == 201
    view = preview(c, other)
    assert view["review"] is None
    return c, one, two, old, ack, dict(view["replacement"], confirm=True)


def ask(app, c, url, key, months):
    rid = start(c, url, QUESTION, key)
    spy = Spy()
    execute(app, spy)
    item = c.get(url).json()["items"][-1]
    assert not spy.requests and snap(c, rid)["attempts"] == 0
    if months:
        assert f"{months} 个日历月" in item["text"] and len(item["citations"]) == 4
        assert all(c.get(REF + x["id"]).status_code == 200 for x in item["citations"])
    else:
        assert not item["citations"] and item["text"] in evidence.REFUSALS.values()
    return rid, item


def hidden(c, url, rid, item):
    h = c.get(url).json()["items"]
    m = next(x for x in h if x["id"] == item["id"])
    assert m["text"] == evidence.DENIED and m["citations"] == [] and not m["partial_text"]
    assert snap(c, rid)["output_message_id"] is None
    for suffix in ("", "?after=2"):
        res = c.get(RUN + rid + "/events" + suffix)
        assert res.status_code == 200 and item["id"] not in res.text and "个日历月" not in res.text
    for ref in item["citations"]:
        assert c.get(REF + ref["id"]).status_code == 404


def inspect(app, one, phase):
    with transaction(app.state.engine) as db:
        assert sql(db, "PRAGMA foreign_keys").scalar() == 1
        assert not sql(db, "PRAGMA foreign_key_check").all()
        assert sql(db, "PRAGMA integrity_check").scalar() == "ok"
        result = [
            sql(
                db,
                f"SELECT count(*) FROM {table} WHERE version_id IN (SELECT id FROM document_version WHERE document_id=?)",
                one["document_id"],
            ).scalar()
            for table in ("document_original", "chunk", "index_entry", "citation", "citation_shell")
        ]
        print(
            "PHASE",
            phase,
            result,
            sql(db, "SELECT state,count(*) FROM cleanup_job GROUP BY state").all(),
        )
        return result


def test_full_lifecycle(app, client, url, tmp_path):
    c, one, two, old, first, body = prepare(app)
    first_answer = ask(app, client, url, "one", 36)
    other = endpoint(two)
    r = confirm(c, other, body)
    assert r.status_code == 201 and r.json()["result"] == "replacement_recorded"
    assert confirm(c, endpoint(one), old).json() == first
    assert confirm(c, other, dict(body, generation=2)).json()["error"]["code"] == "KEY_CONFLICT"
    assert [v["status"] for v in c.get(versions(one)).json()["items"]] == ["active", "retired"]
    assert preview(c, endpoint(one))["replacement"] is None
    hidden(client, url, *first_answer)
    second = ask(app, client, url, "two", 48)
    assert build(c, other, 4, "extra").status_code == 201
    impact = progress(c, one)["impact"]
    assert impact["answers"] == 2 and impact["revisions"] == [1, 2] and impact["generations"] == 3
    assert inspect(app, one, "before") == [2, 8, 12, 8, 0]
    w = review(c, one)
    ack = remove(c, one, w)
    assert ack.status_code == 202 and ack.json()["version"] == 5
    assert remove(c, one, dict(w, confirm=False)).status_code == 409
    assert remove(c, one, w, "other").status_code == 412
    assert inspect(app, one, "pending") == [2, 8, 12, 8, 0]
    restarted = create_app(tmp_path / "test.db")
    it = login(restarted, "it_north")
    assert remove(it, one, w).json() == ack.json()
    assert confirm(it, other, body).json() == r.json()
    assert confirm(it, endpoint(one), old).json() == first
    assert confirm(it, other, body, "late").status_code == 404
    assert it.get(ROOT).json()["items"][0]["active_version_id"] is None
    for target in (one, two):
        assert it.get(endpoint(target) + "/chunks").status_code == 404
        assert build(it, endpoint(target), 5, "late").status_code == 404
    for who in (client, login(restarted)):
        hidden(who, url, *first_answer)
        hidden(who, url, *second)
    ask(app, client, url, "pending", None)
    cleanup.sweep(restarted.state.engine)
    cleanup.sweep(restarted.state.engine)
    assert inspect(app, one, "done") == [0, 0, 0, 0, 8]
    with transaction(app.state.engine) as db:
        assert not sql(
            db, "SELECT 1 FROM message WHERE role='assistant' AND instr(text,'个日历月')>0"
        ).first()
    assert progress(it, one)["batches"][0]["done"] == 5
    hidden(client, url, *second)
    ask(app, client, url, "done", None)
    start(client, url, "你好", "chat")
    spy = Spy()
    execute(app, spy)
    assert spy.requests == [[("user", "你好")]]
    with pytest.raises(RuntimeError, match="backup"):
        command.downgrade(migration(tmp_path), "007")
    restarted.state.engine.dispose()


@pytest.mark.parametrize("operation", ["switch", "remove"])
@pytest.mark.parametrize("same", [True, False])
def test_competing_requests(app, operation, same):
    c, one, two, _, _, body = prepare(app)
    w = review(c, one)
    gate = Barrier(2)

    def run(i):
        it = login(app, "it_north")
        gate.wait(5)
        key = "same" if same else str(i)
        return (
            confirm(it, endpoint(two), body, key)
            if operation == "switch"
            else remove(it, one, w, key)
        )

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(run, range(2))
    ok = 201 if operation == "switch" else 202
    if same:
        assert a.status_code == b.status_code == ok and a.json() == b.json()
    else:
        assert sorted([a.status_code, b.status_code]) == [ok, 409 if operation == "switch" else 412]
    assert c.get(ROOT).json()["items"][0]["version"] == 4
    inspect(app, one, "concurrent")


@pytest.mark.parametrize("alias,expected", [("lin", 403), ("chen", 403), ("it_south", 404)])
def test_scope_and_csrf(app, alias, expected):
    c, one, two, _, _, body = prepare(app)
    other = login(app, alias)
    w = review(c, one)
    assert other.get(path(one) + "/lifecycle").status_code == expected
    assert confirm(other, endpoint(two), body).status_code == expected
    assert remove(other, one, w).status_code == expected
    assert retry(other, one, 4, 4).status_code == expected
    assert remove(c, one, w, **{"If-Match": "*"}).status_code == 412
    assert remove(c, one, w, **{"X-CSRF-Token": "invalid"}).status_code == 403
    assert remove(c, one, dict(w, confirm=False)).status_code == 422
    assert remove(c, one, dict(w, review_sha256="0" * 64)).status_code == 409
    assert confirm(c, endpoint(two), dict(body, replaces=two["version_id"])).status_code == 409


@pytest.mark.parametrize("race", ["grant", "version", "index", "answer", "tamper", "different_doc"])
def test_stale_review(app, client, url, race):
    c, one, two, _, _, body = prepare(app)
    w = review(c, one)
    target = endpoint(two)
    if race == "grant":
        with transaction(app.state.engine, True) as db:
            sql(db, "DELETE FROM document_grant")
    elif race == "version":
        assert (
            post(c, versions(one), dict(REV, expected_version=3), key="another").status_code == 201
        )
    elif race == "index":
        assert build(c, target, 3, "new").status_code == 201
    elif race == "answer":
        ask(app, client, url, "old", 36)
    elif race == "tamper":
        body["review_sha256"] = "0" * 64
    else:
        other = post(c, key="else").json()
        target = endpoint(other)
        checked(c, target)
    if race in ("answer", "index", "grant", "version"):
        assert remove(c, one, w).status_code in (404, 409, 412)
    if race != "answer":
        assert confirm(c, target, body).status_code == (404 if race == "grant" else 409)
    ask(app, client, url, "still", 36)


@pytest.mark.parametrize("table", ["retirement", "withdrawal", "cleanup_job", "withdrawn_version"])
def test_ignored_write_rolls_back(app, client, url, table):
    c, one, two, _, _, body = prepare(app)
    with transaction(app.state.engine, True) as db:
        sql(db, f"CREATE TRIGGER omit BEFORE INSERT ON {table} BEGIN SELECT RAISE(IGNORE); END")
    r = confirm(c, endpoint(two), body) if table == "retirement" else remove(c, one, review(c, one))
    assert r.status_code == 503
    assert progress(c, one)["batches"] == []
    assert c.get(ROOT).json()["items"][0]["version"] == 3
    ask(app, client, url, "old", 36)


@pytest.mark.parametrize("when", ["before", "start", "end"])
def test_window(app, client, url, monkeypatch, when):
    c = login(app, "it_north")
    one = post(c).json()
    two = post(c, versions(one), dict(REV, effective_from=FROM, effective_to=TO), UPGRADED).json()
    assert confirm(c, endpoint(one), checked(c, endpoint(one), 2)).status_code == 201
    target = endpoint(two)
    assert build(c, target, 3).status_code == 201
    body = dict(preview(c, target)["replacement"], confirm=True)
    now = [{"before": "2026-12-31T23:59:59Z", "start": FROM, "end": TO}[when]]
    monkeypatch.setattr(index_state, "utc_now", lambda: now[0])
    assert confirm(c, target, body).status_code == (201 if when == "start" else 409)
    ask(app, client, url, "clock", 48 if when == "start" else 36)
    if when == "start":
        now[0] = TO
        ask(app, client, url, "expired", None)
        assert not progress(c, one)["batches"]
        assert c.get(ROOT).json()["items"][0]["active_version_id"] is None


def test_partial_failure_reopen_retry_and_same_content(app, client, url, tmp_path):
    c, one, two, _, _, body = prepare(app)
    assert confirm(c, endpoint(two), body).status_code == 201
    answer = ask(app, client, url, "new", 48)
    w = review(c, one)
    batch = remove(c, one, w).json()["version"]
    engine = app.state.engine
    with transaction(engine, True) as db:
        sql(
            db,
            f"""CREATE TRIGGER fail_chunk BEFORE DELETE ON chunk
            WHEN OLD.version_id='{two["version_id"]}' BEGIN SELECT RAISE(ABORT,'synthetic'); END""",
        )
    cleanup.sweep(engine)
    assert inspect(app, one, "failed") == [1, 4, 4, 4, 0]
    state = progress(c, one)["batches"][0]
    assert state["done"] == state["failed"] == 2 and state["error"] == "CLEANUP_FAILED"
    hidden(client, url, *answer)
    ask(app, client, url, "fault", None)
    other = create_app(tmp_path / "test.db")
    it = login(other, "it_north")
    cleanup.sweep(other.state.engine)
    assert progress(it, one)["batches"][0] == state
    hidden(login(other), url, *answer)
    ask(other, login(other), url, "restart", None)
    three = post(it, versions(one), dict(REV, expected_version=batch), UPGRADED, key="third").json()
    fresh = endpoint(three)
    assert confirm(it, fresh, checked(it, fresh, batch + 1)).status_code == 201
    south = release(other, UPGRADED, "south")
    same = release(other, UPGRADED)
    with transaction(engine, True) as db:
        sql(db, "DROP TRIGGER fail_chunk")
    assert retry(it, one, batch, batch).status_code == 412
    ok = retry(it, one, batch, batch + 2)
    assert ok.status_code == 202
    cleanup.sweep(engine)
    assert retry(it, one, batch, batch + 2).json() == ok.json()
    assert retry(it, one, batch, batch + 1).status_code == 409
    assert inspect(app, one, "new-preserved") == [1, 4, 4, 0, 4]
    assert progress(it, one)["batches"][0]["done"] == 4
    for target in (same, south):
        assert inspect(app, target, "unrelated") == [1, 4, 4, 0, 0]
    ask(app, client, url, "working", 48)
    assert "48 个日历月" in preview(it, fresh)["items"][2]["text"]
    hidden(client, url, *answer)
    other.state.engine.dispose()


def test_markers_and_immutable_siblings(app):
    c = login(app, "it_north")
    marker = "SYNTHETIC-ONLY-B6-紫杉"
    raw = ("# " + marker + "\n\n" + marker).encode()
    one = post(c, raw=raw).json()
    other = post(c, raw=raw, key="sibling").json()
    for t in (one, other):
        checked(c, endpoint(t))
    assert marker in c.get(endpoint(one) + "/chunks").text
    assert remove(c, one, review(c, one)).status_code == 202
    for stage in ("pending", "done"):
        if stage == "done":
            cleanup.sweep(app.state.engine)
        assert marker not in c.get(endpoint(one) + "/chunks").text + c.get(versions(one)).text
        assert marker in c.get(endpoint(other) + "/chunks").text
        with transaction(app.state.engine, True) as db:
            for table in ("chunk", "index_entry", "document_original"):
                with pytest.raises(IntegrityError):
                    sql(db, f"DELETE FROM {table} WHERE version_id=?", other["version_id"])
            for table in ("withdrawn_version", "withdrawal", "cleanup_job"):
                with pytest.raises(IntegrityError):
                    sql(db, f"DELETE FROM {table}")
            for v in (one, other):
                found = sql(
                    db,
                    """SELECT count(*) FROM chunk c JOIN document_original o USING(version_id)
                    WHERE version_id=? AND instr(c.text,?) AND instr(c.headings,?) AND instr(o.content,?)""",
                    v["version_id"],
                    marker,
                    marker,
                    marker.encode(),
                ).scalar()
                assert found == int(stage == "pending" or v == other)
                print("MARKER", stage, "withdrawn" if v == one else "sibling", found)


@pytest.mark.parametrize("action", ["switch", "remove"])
@pytest.mark.parametrize("gate", ["proposal", "source", "history", "snapshot"])
def test_in_flight_barriers(app, client, url, monkeypatch, action, gate):
    c, one, two, _, _, body = prepare(app)
    rid, item = ask(app, client, url, "initial", 36)
    w = review(c, one)
    ready, go = Event(), Event()
    if gate == "proposal":
        rid = start(client, url, QUESTION, "race")
        target, name = evidence, "propose"

        def attempt():
            return execute(app, Spy())
    else:
        target, name = knowledge, "visible"

        def attempt():
            return client.get(
                {"source": REF + item["citations"][0]["id"], "history": url, "snapshot": RUN + rid}[
                    gate
                ]
            )

    original = getattr(target, name)

    def delayed(*args, **kwargs):
        value = original(*args, **kwargs)
        ready.set()
        assert go.wait(8)
        return value

    monkeypatch.setattr(target, name, delayed)
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(attempt)
        try:
            assert ready.wait(5)
            if action == "switch":
                assert confirm(c, endpoint(two), body).status_code == 201
            else:
                assert remove(c, one, w).status_code == 202
        finally:
            go.set()
        result = task.result()
    if gate == "proposal":
        assert snap(client, rid)["status"] == "completed"
        assert client.get(url).json()["items"][-1]["text"] in evidence.REFUSALS.values()
    else:
        assert result.status_code == 404 and "个日历月" not in result.text
        hidden(client, url, rid, item)


def test_late_build_and_crash_rollback(app, monkeypatch, tmp_path):
    c = login(app, "it_north")
    one = post(c).json()
    gate, go = Event(), Event()
    original = indexing.generate

    def delay(chunks):
        gate.set()
        assert go.wait(6)
        return original(chunks)

    monkeypatch.setattr(indexing, "generate", delay)
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(build, login(app, "it_north"), endpoint(one))
        try:
            assert gate.wait(5)
            assert remove(c, one, review(c, one)).status_code == 202
        finally:
            go.set()
        assert job.result().status_code == 404
    with monkeypatch.context() as m:
        real = cleanup.erase

        def interrupt(*args):
            real(*args)
            raise SystemExit

        m.setattr(cleanup, "erase", interrupt)
        with pytest.raises(SystemExit):
            cleanup.process_one(app.state.engine)
    assert inspect(app, one, "interrupted") == [1, 4, 0, 0, 0]
    app.state.engine.dispose()
    restarted = create_app(tmp_path / "test.db")
    with login(restarted, "it_north") as it:
        deadline = time.monotonic() + 12
        while progress(it, one)["batches"][0]["done"] != 2 and time.monotonic() < deadline:
            time.sleep(0.1)
        assert inspect(restarted, one, "recovered") == [0, 0, 0, 0, 0]
        assert build(it, endpoint(one)).status_code == 404


@pytest.mark.parametrize("action", ["switch", "remove", "replay"])
def test_revoke_while_blocked(app, action):
    c, one, two, _, _, body = prepare(app)
    w = review(c, one)
    if action == "replay":
        assert remove(c, one, w).status_code == 202
    gate = Event()

    def wait(conn, cursor, statement, *args):
        if statement == "BEGIN IMMEDIATE":
            gate.set()

    engine = app.state.engine
    with ThreadPoolExecutor(1) as pool:
        with transaction(engine, True) as db:
            event.listen(engine, "before_cursor_execute", wait)
            job = (
                pool.submit(confirm, c, endpoint(two), body)
                if action == "switch"
                else pool.submit(remove, c, one, w)
            )
            assert gate.wait(4)
            sql(db, "DELETE FROM document_grant")
        assert job.result().status_code == 404
    with transaction(engine) as db:
        assert sql(db, "SELECT version FROM document").scalar() == (4 if action == "replay" else 3)


def test_duplicate_marker_rollback_when_cleanup_write_ignored(app):
    c = login(app, "it_north")
    one = post(c).json()
    assert remove(c, one, review(c, one)).status_code == 202
    with transaction(app.state.engine, True) as db:
        sql(
            db,
            "CREATE TRIGGER ignore_blob BEFORE DELETE ON document_original BEGIN SELECT RAISE(IGNORE); END",
        )
    cleanup.sweep(app.state.engine)
    assert progress(c, one)["batches"][0]["failed"] == 1
    assert inspect(app, one, "ignored") == [1, 4, 0, 0, 0]


@pytest.mark.parametrize("action", ["switch", "remove"])
def test_lost_response_and_reopen(app, action, tmp_path):
    import asyncio
    import json

    c, one, two, _, _, body = prepare(app)
    w = review(c, one)

    def invoke(it):
        return confirm(it, endpoint(two), body) if action == "switch" else remove(it, one, w)

    sent = []
    switching = action == "switch"
    headers = {
        "host": "127.0.0.1:5173",
        "origin": "http://127.0.0.1:5173",
        "cookie": "wm_session=" + c.cookies["wm_session"],
        "x-csrf-token": c.headers["x-csrf-token"],
        "content-type": "application/json",
        "idempotency-key": "publish" if switching else "withdraw",
        "if-match": '"3"',
    }
    scope = {
        "type": "http",
        "method": "POST" if switching else "DELETE",
        "path": endpoint(two) + "/publish" if switching else path(one),
        "scheme": "http",
        "query_string": b"",
        "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
    }

    async def receive():
        return {
            "type": "http.request",
            "body": json.dumps(body if switching else w).encode(),
            "more_body": False,
        }

    async def drop(event):
        sent.append(event["status"])
        raise OSError("synthetic response loss")

    with pytest.raises(OSError):
        asyncio.run(app(scope, receive, drop))
    assert sent == [201 if action == "switch" else 202]
    app.state.engine.dispose()
    new = create_app(tmp_path / "test.db")
    it = login(new, "it_north")
    assert invoke(it).json()["version"] == 4
    assert it.get(ROOT).json()["items"][0]["version"] == 4
    with transaction(new.state.engine) as db:
        assert sql(db, "SELECT count(*) FROM retirement").scalar() == int(action == "switch")
        assert sql(db, "SELECT count(*) FROM withdrawal").scalar() == int(action == "remove")
    new.state.engine.dispose()


def test_switch_versus_withdraw(app):
    c, one, two, _, _, body = prepare(app)
    w = review(c, one)
    gate = Barrier(2)

    def run(i):
        it = login(app, "it_north")
        gate.wait(5)
        return remove(it, one, w) if i else confirm(it, endpoint(two), body)

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(run, range(2))
    assert (a.status_code, b.status_code) in {(201, 412), (404, 202)}
    doc = c.get(ROOT).json()["items"][0]
    assert doc["version"] == 4 and doc["active_version_id"] == (
        two["version_id"] if a.status_code == 201 else None
    )


def test_replay_rechecks_terminal_between_frames(app, client, url, monkeypatch):
    from workmate import events

    c, one, *_ = published(app)
    rid, item = ask(app, client, url, "old", 36)
    w = review(c, one)
    original = events.batch
    observed = []

    def race(*args):
        page = original(*args)
        if not observed:
            observed.append(True)
            assert remove(c, one, w).status_code == 202
        return page

    monkeypatch.setattr(events, "batch", race)
    replay = client.get(RUN + rid + "/events?after=2")
    assert observed and replay.status_code == 200 and replay.text.count("run.completed") >= 1
    assert item["id"] not in replay.text


def test_withdraw_after_missing_anchor(app, client, url):
    c, one, *_ = published(app)
    rid, item = ask(app, client, url, "old", 36)
    with transaction(app.state.engine, True) as db:
        sql(db, "DELETE FROM citation WHERE message_id=?", item["id"])
    hidden(client, url, rid, item)
    assert progress(c, one)["impact"]["answers"] == 1
    assert remove(c, one, review(c, one)).status_code == 202
    cleanup.sweep(app.state.engine)
    with transaction(app.state.engine) as db:
        assert sql(db, "SELECT text FROM message WHERE id=?", item["id"]).scalar() == ""
