import asyncio
import json
import math
import struct
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Barrier, Event

import pytest
from alembic import command
from alembic.config import Config
from conftest import login
from sqlalchemy.exc import IntegrityError
from test_document_api import CREATE, RAW, REV, ROOT, UPGRADED, counts, post, versions
from test_reliability import execute, start

from workmate import index_state, indexing
from workmate.db import transaction
from workmate.main import create_app
from workmate.provider import MockProvider
from workmate.store import sql

BASE = "/api/v1/document-versions/"
FROM = "2027-01-01T00:00:00Z"
TO = "2027-02-01T00:00:00Z"


def endpoint(receipt):
    return BASE + receipt["version_id"]


def build(c, path, version=1, key="build"):
    return c.post(
        path + "/reindex", json={"expected_version": version}, headers={"Idempotency-Key": key}
    )


def confirm(c, path, body, key="publish"):
    return c.post(path + "/publish", json=body, headers={"Idempotency-Key": key})


def preview(c, path):
    r = c.get(path + "/chunks")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    return r.json()


def checked(c, path, version=1, key="build"):
    assert build(c, path, version, key).status_code == 201
    view = preview(c, path)
    assert view["index"]["status"] == "ready"
    return dict(view["review"], confirm=True)


def facts(app):
    with transaction(app.state.engine) as db:
        assert sql(db, "PRAGMA foreign_key_check").all() == []
        assert sql(db, "PRAGMA integrity_check").scalar() == "ok"
        return (
            sql(db, "SELECT version,active_version_id FROM document").one(),
            sql(db, "SELECT generation,status FROM index_generation ORDER BY generation").all(),
            sql(db, "SELECT count(*) FROM index_entry").scalar(),
            sql(db, "SELECT count(*) FROM publication").scalar(),
        )


@pytest.fixture
def draft(app):
    c = login(app, "it_north")
    receipt = post(c).json()
    return c, receipt, endpoint(receipt)


def test_three_levels_first_publish_and_no_replacement(app, draft, client, url, caplog):
    c, one, path = draft
    second = post(c, versions(one), REV, UPGRADED).json()
    other = endpoint(second)
    assert c.get(ROOT).json()["items"][0]["active_version_id"] is None
    assert all(v["index"] is None for v in c.get(versions(one)).json()["items"])
    assert preview(c, path)["review"] is None
    body = checked(c, path, 2)
    assert build(c, path, 2).json()["generation"] == 1
    page = c.get(path + "/chunks?limit=2").json()
    assert page["review"] == preview(c, path)["review"]
    assert "本人领用并在用" in page["items"][1]["text"]
    tail = c.get(path + "/chunks?cursor=" + page["next_cursor"]).json()
    assert tail["next_cursor"] is None and [x["ordinal"] for x in tail["items"]] == [3, 4]
    assert c.get(other + "/chunks?cursor=" + page["next_cursor"]).status_code == 404
    assert c.get(path + "/chunks?limit=101").status_code == 422
    third = tail["items"][0]
    assert (third["first_paragraph"], third["last_paragraph"]) == (5, 8)
    assert "换机条件与例外" in third["headings"][-1]
    for phrase in ["36 个日历月", "不得重复申请", "申请由 IT 审核"]:
        assert phrase in third["text"]
    for chunk in page["items"] + tail["items"]:
        assert RAW[chunk["byte_start"] : chunk["byte_end"]].decode() == chunk["text"]
        assert RAW.decode()[chunk["start"] : chunk["end"]] == chunk["text"]
        assert RAW.decode()[chunk["source_start"] : chunk["source_end"]] == chunk["text"]
        assert chunk["text_sha256"] == sha256(chunk["text"].encode()).hexdigest()
    assert facts(app) == ((2, None), [(1, "ready")], 4, 0)
    r = confirm(c, path, body)
    assert r.status_code == 201 and r.json()["version"] == 3
    assert post(c).json() == one and post(c, versions(one), REV, UPGRADED).json() == second
    assert confirm(c, path, body).json() == r.json()
    assert confirm(c, path, dict(body, generation=2)).status_code == 409
    assert build(c, path, 2).status_code == 201
    assert build(c, path, 3).status_code == 409
    assert build(c, other, 3).status_code == 201
    assert confirm(c, other, body).status_code == 409
    assert facts(app)[0] == (3, one["version_id"]) and facts(app)[3] == 1
    assert c.get(versions(one)).json()["items"][1]["publication"]["effective"]
    assert preview(c, other)["review"] is None
    start(client, url, "合成问句")
    assert execute(app, MockProvider(0)) == [("user", "合成问句")]
    rid = client.get(url).json()["items"][0]["run_id"]
    for text in (client.get(url).text, client.get(f"/api/v1/runs/{rid}/events").text, caplog.text):
        assert "36 个日历月" not in text and "申请由 IT" not in text
    assert counts(app) == (1, 2, 8, 2, 2)


def test_untrusted_text_and_crlf(app):
    c = login(app, "it_north")
    raw = (
        b"\xef\xbb\xbf"
        + "# 样例\r\n\r\n<script>not_a_command()</script>\r\nhttps://example.invalid/".encode()
    )
    path = endpoint(post(c, raw=raw).json())
    checked(c, path)
    r = c.get(path + "/chunks")
    assert (
        r.headers["content-type"] == "application/json"
        and r.headers["x-content-type-options"] == "nosniff"
    )
    item = r.json()["items"][0]
    assert item["source_start"] == 1 and item["byte_start"] == 3
    assert item["text"] == raw.decode("utf-8-sig").replace("\r\n", "\n")
    assert set(item) == {
        "id",
        "ordinal",
        "headings",
        "first_paragraph",
        "last_paragraph",
        "start",
        "end",
        "source_start",
        "source_end",
        "byte_start",
        "byte_end",
        "text",
        "text_sha256",
    }


@pytest.mark.parametrize("alias,status", [("lin", 403), ("chen", 403), ("it_south", 404)])
def test_no_management_access(app, draft, alias, status):
    c, _, path = draft
    body = checked(c, path)
    assert confirm(c, path, body).status_code == 201
    stranger = login(app, alias)
    for target in (path, BASE + "0" * 32):
        for r in (
            stranger.get(target + "/chunks"),
            build(stranger, target),
            confirm(stranger, target, body),
        ):
            assert r.status_code == status and r.headers["cache-control"] == "no-store"
            assert r.json()["request_id"] == r.headers["x-request-id"]
            assert "虚构设备" not in r.text and body["raw_sha256"] not in r.text


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("role", "it", 422),
        ("scope", "north", 422),
        ("status", "ready", 422),
        ("expected_version", True, 422),
        ("generation", 1.0, 422),
        ("confirm", 1, 422),
        ("confirm", False, 422),
        ("expected_version", 4, 409),
        ("generation", 2, 409),
        ("review_sha256", "a" * 64, 409),
        ("raw_sha256", "f" * 64, 409),
        ("effective_from", FROM, 409),
        ("effective_to", TO, 409),
    ],
)
def test_review_binding(app, draft, field, value, code):
    c, _, path = draft
    body = checked(c, path)
    assert confirm(c, path, {**body, field: value}).status_code == code
    assert facts(app) == ((1, None), [(1, "ready")], 4, 0)


def test_auth_required_for_writes_and_receipt(app, draft):
    c, _, path = draft
    body = checked(c, path)
    for action, data in (("/publish", body), ("/reindex", {"expected_version": 1})):
        for header, value, code in [
            ("Origin", "http://outside.invalid", 403),
            ("Host", "outside.invalid", 403),
            ("X-CSRF-Token", "wrong", 403),
            ("Idempotency-Key", " ", 422),
        ]:
            assert c.post(path + action, json=data, headers={header: value}).status_code == code
    assert confirm(c, path, body).status_code == 201
    with transaction(app.state.engine, True) as db:
        sql(db, "DELETE FROM document_grant")
    assert (
        confirm(c, path, body).status_code
        == build(c, path).status_code
        == c.get(path + "/chunks").status_code
        == 404
    )
    assert c.delete("/api/v1/demo/sessions/current").status_code == 204
    assert (
        confirm(c, path, body).status_code
        == build(c, path).status_code
        == c.get(path + "/chunks").status_code
        == 401
    )


def test_window_and_historical_receipt(app, monkeypatch):
    c = login(app, "it_north")
    when = ["2026-12-31T23:59:59Z"]
    monkeypatch.setattr(index_state, "utc_now", lambda: when[0])
    path = endpoint(post(c, meta=dict(CREATE, effective_from=FROM, effective_to=TO)).json())
    body = checked(c, path)
    for when[0] in ["2026-12-31T23:59:59Z", TO]:
        assert confirm(c, path, body).status_code == 409
    when[0] = FROM
    original = confirm(c, path, body)
    assert original.status_code == 201 and preview(c, path)["publication"]["effective"]
    assert c.get(ROOT).json()["items"][0]["active_version_id"] == original.json()["version_id"]
    when[0] = TO
    assert not preview(c, path)["publication"]["effective"]
    assert c.get(ROOT).json()["items"][0]["active_version_id"] is None
    assert confirm(c, path, body).json() == original.json()
    assert "effective" not in original.json() and facts(app)[3] == 1


@pytest.mark.parametrize(
    "bad", ["missing", "duplicate", "cross", "wrong-size", "nan", "infinite", "zero", "permuted"]
)
def test_invalid_vectors_never_ready(app, draft, monkeypatch, bad):
    c, _, path = draft
    generate = indexing.generate

    def change(chunks):
        values = generate(chunks)
        if bad == "missing":
            return values[:-1]
        if bad == "duplicate":
            return [values[1], *values[1:]]
        if bad == "cross":
            values[0] = ("other", *values[0][1:])
        else:
            vector = {
                "wrong-size": b"0" * 4,
                "nan": struct.pack("<16d", *([math.nan] * 16)),
                "infinite": struct.pack("<16d", *([math.inf] * 16)),
                "zero": bytes(128),
                "permuted": values[1][3],
            }[bad]
            values[0] = (*values[0][:3], vector)
        return values

    monkeypatch.setattr(indexing, "generate", change)
    assert build(c, path).status_code == 409
    assert preview(c, path)["index"]["error"] == "INVALID_INDEX"
    assert facts(app) == ((1, None), [(1, "failed")], 0, 0)


@pytest.mark.parametrize(
    "field",
    [
        "raw",
        "headings",
        "last_paragraph",
        "ordinal",
        "start",
        "source_end",
        "byte_start",
        "text_sha256",
        "text",
        "count",
    ],
)
def test_malformed_source_fixture(app, draft, monkeypatch, field):
    c, _, path = draft
    source = indexing.source

    def corrupt(db, v):
        raw, chunks = source(db, v)
        if field == "raw":
            raw = b"x" + raw[1:]
        elif field == "count":
            chunks.pop()
        else:
            chunks[0][field] = {"headings": "[]", "text_sha256": "a" * 64, "text": "other"}.get(
                field, 999
            )
        return raw, chunks

    monkeypatch.setattr(indexing, "source", corrupt)
    assert build(c, path).status_code == 409
    assert facts(app) == ((1, None), [(1, "failed")], 0, 0)


def test_generation_determinism_and_stale_review(app, draft, monkeypatch):
    c, one, path = draft
    old = checked(c, path)
    fresh = checked(c, path, key="new")
    assert confirm(c, path, old).status_code == 409
    assert confirm(c, path, fresh).status_code == 201
    with transaction(app.state.engine, True) as db:
        entries = (
            sql(db, "SELECT vector FROM index_entry ORDER BY generation,ordinal").scalars().all()
        )
        assert entries[:4] == entries[4:] and len(entries) == 8
        for b in entries:
            assert len(b) == 128 and math.isclose(math.hypot(*struct.unpack("<16d", b)), 1)
        for table in ("publication", "index_entry", "index_generation"):
            with pytest.raises(IntegrityError):
                sql(db, f"DELETE FROM {table}")
            with pytest.raises(IntegrityError):
                sql(db, f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}")
        with pytest.raises(IntegrityError):
            sql(db, "UPDATE document SET active_version_id=NULL")
    with monkeypatch.context() as m:
        m.setattr(indexing, "generate", lambda chunks: [])
        assert build(c, path, 2, "bad").status_code == 409
    assert build(c, path, 2, "bad").status_code == 409
    view = preview(c, path)
    assert view["index"]["status"] == "failed" and view["publication"]["generation"] == 2
    assert build(c, path, 2, "retry").json()["generation"] == 4
    assert preview(c, path)["publication"]["generation"] == 2
    assert facts(app) == (
        (2, one["version_id"]),
        [(1, "ready"), (2, "ready"), (3, "failed"), (4, "ready")],
        12,
        1,
    )


@pytest.mark.parametrize("operation", ["same", "different", "other_revision"])
def test_first_publication_race(app, draft, operation):
    c, one, path = draft
    other = endpoint(post(c, versions(one), REV, UPGRADED).json())
    bodies = {p: checked(c, p, 2) for p in (path, other)}
    clients = [login(app, "it_north") for _ in range(2)]
    gate = Barrier(2)

    def submit(i):
        p = other if i and operation == "other_revision" else path
        gate.wait(5)
        return confirm(clients[i], p, bodies[p], "same" if operation == "same" else str(i))

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(submit, [0, 1])
    if operation == "same":
        assert a.status_code == b.status_code == 201 and a.json() == b.json()
    else:
        assert sorted([a.status_code, b.status_code]) == [201, 409]
    winner = (a if a.status_code == 201 else b).json()
    assert facts(app) == ((3, winner["version_id"]), [(1, "ready"), (1, "ready")], 8, 1)


@pytest.mark.parametrize(
    "interleave,code",
    [("revoke", 404), ("disabled", 401), ("switch", 401), ("new_version", 409), ("recover", 409)],
)
def test_build_race_and_late_result(app, draft, monkeypatch, interleave, code):
    c, one, path = draft
    engine = app.state.engine
    other = login(app, "it_north")
    gate = Event()
    release = Event()
    original = indexing.generate

    def delayed(chunks):
        values = original(chunks)
        if not gate.is_set():
            gate.set()
            assert release.wait(6)
        return values

    monkeypatch.setattr(indexing, "generate", delayed)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(build, c, path)
        try:
            assert gate.wait(4)
            assert preview(other, path)["index"]["status"] == "indexing"
            assert build(other, path).status_code == 409
            assert build(other, path, key="parallel").status_code == 409
            if interleave == "recover":
                indexing.recover_indexes(engine)
                assert build(other, path, key="new").status_code == 201
            elif interleave == "new_version":
                assert post(other, versions(one), REV, UPGRADED).status_code == 201
            elif interleave == "switch":
                assert (
                    c.post("/api/v1/demo/sessions", json={"fixture_alias": "chen"}).status_code
                    == 201
                )
            else:
                with transaction(engine, True) as db:
                    if interleave == "revoke":
                        sql(db, "DELETE FROM document_grant")
                    else:
                        sql(db, "UPDATE employee SET active=0 WHERE id='it_north'")
        finally:
            release.set()
        assert pending.result().status_code == code
    if interleave == "recover":
        assert facts(app) == ((1, None), [(1, "failed"), (2, "ready")], 4, 0)
    else:
        assert facts(app)[1:] == ([(1, "failed")], 0, 0)


def test_real_lifespan_recovers_reserved_attempt(app, draft, tmp_path):
    c, one, path = draft
    from workmate.document_store import Access

    access = Access(c.cookies["wm_session"], c.headers["x-csrf-token"])
    assert indexing.reserve(app.state.engine, access, one["version_id"], "build", 1) == (1, False)
    app.state.engine.dispose()
    restarted = create_app(tmp_path / "test.db")
    with login(restarted, "it_north") as it:
        assert preview(it, path)["index"]["error"] == "INTERRUPTED"
        assert build(it, path).status_code == 409
        assert build(it, path, key="retry").json()["generation"] == 2
        assert facts(restarted) == ((1, None), [(1, "failed"), (2, "ready")], 4, 0)


@pytest.mark.parametrize("action", ["expire", "revoke", "disable", "session"])
def test_publish_rechecks_after_waiting_for_write_lock(app, monkeypatch, action):
    from sqlalchemy import event

    c = login(app, "it_north")
    path = endpoint(post(c, meta=dict(CREATE, effective_to=TO)).json())
    now = [FROM]
    monkeypatch.setattr(index_state, "utc_now", lambda: now[0])
    body = checked(c, path)
    engine = app.state.engine
    waiting = Event()

    def observe(conn, cursor, statement, parameters, context, many):
        if statement == "BEGIN IMMEDIATE":
            waiting.set()

    with ThreadPoolExecutor(1) as pool:
        with transaction(engine, True) as db:
            event.listen(engine, "before_cursor_execute", observe)
            future = pool.submit(confirm, c, path, body)
            assert waiting.wait(4)
            if action == "expire":
                now[0] = TO
            elif action == "revoke":
                sql(db, "DELETE FROM document_grant")
            elif action == "disable":
                sql(db, "UPDATE employee SET active=0 WHERE id='it_north'")
            else:
                sql(db, "UPDATE session SET expires=0")
        assert (
            future.result().status_code
            == {"expire": 409, "revoke": 404, "disable": 401, "session": 401}[action]
        )
    assert facts(app) == ((1, None), [(1, "ready")], 4, 0)


@pytest.mark.parametrize("table", ["index_entry", "publication"])
def test_atomic_failure(app, draft, table):
    c, _, path = draft
    if table == "publication":
        body = checked(c, path)
    when = "WHEN NEW.ordinal=3" if table == "index_entry" else ""
    with transaction(app.state.engine, True) as db:
        sql(
            db,
            f"""CREATE TRIGGER injection BEFORE INSERT ON {table} {when}
                  BEGIN SELECT RAISE(ABORT,'synthetic-private-detail'); END""",
        )
    r = build(c, path) if table == "index_entry" else confirm(c, path, body)
    assert r.status_code == 503 and "synthetic-private-detail" not in r.text
    with transaction(app.state.engine, True) as db:
        sql(db, "DROP TRIGGER injection")
    if table == "index_entry":
        assert facts(app) == ((1, None), [(1, "failed")], 0, 0)
        assert build(c, path, key="next").status_code == 201
    else:
        assert facts(app) == ((1, None), [(1, "ready")], 4, 0)
        assert confirm(c, path, body).status_code == 201


def test_lock_timeout(app, draft):
    c, _, path = draft
    body = checked(c, path)
    with transaction(app.state.engine, True):
        assert confirm(c, path, body).status_code == 503
    assert facts(app) == ((1, None), [(1, "ready")], 4, 0)
    assert confirm(c, path, body).status_code == 201


def test_sqlite_owner_and_manifest_validation(app, draft, monkeypatch):
    c, one, path = draft
    other = post(c, key="other").json()
    body = checked(c, path)
    with transaction(app.state.engine, True) as db, pytest.raises(IntegrityError):
        sql(
            db,
            """INSERT INTO publication(document_id,version_id,generation,document_version,
             published_at,actor,request_key,fingerprint) VALUES(?,?,1,1,?,'it_north','bad','x')""",
            other["document_id"],
            one["version_id"],
            FROM,
        )
    source = indexing.source

    def mismatch(db, v):
        raw, chunks = source(db, v)
        chunks[0]["first_paragraph"] += 1
        return raw, chunks

    monkeypatch.setattr(indexing, "source", mismatch)
    assert confirm(c, path, body).status_code == 409
    assert preview(c, path)["publication"] is None


def test_downgrade_refuses_index_and_legacy_pointer(app, draft, tmp_path):
    c, one, path = draft
    cfg = Config("alembic.ini")
    cfg.attributes["database"] = tmp_path / "test.db"
    command.downgrade(cfg, "003")
    with transaction(app.state.engine, True) as db:
        sql(db, "UPDATE document SET active_version_id=?", one["version_id"])
    with pytest.raises(RuntimeError, match="legacy pointer"):
        command.upgrade(cfg, "head")
    with transaction(app.state.engine, True) as db:
        assert sql(db, "SELECT version_num FROM alembic_version").scalar() == "003"
        assert sql(db, "SELECT active_version_id FROM document").scalar() == one["version_id"]
        assert not sql(db, "SELECT 1 FROM sqlite_master WHERE name='index_generation'").first()
        sql(db, "UPDATE document SET active_version_id=NULL")
    command.upgrade(cfg, "head")
    command.upgrade(cfg, "head")
    assert facts(app) == ((1, None), [], 0, 0)
    checked(c, path)
    with pytest.raises(RuntimeError, match="backup"):
        command.downgrade(cfg, "003")
    assert facts(app) == ((1, None), [(1, "ready")], 4, 0)


def test_send_failure_after_commit_and_restart(app, draft, tmp_path):
    c, one, path = draft
    body = checked(c, path)

    async def send_and_drop():
        headers = {
            "host": "127.0.0.1:5173",
            "origin": "http://127.0.0.1:5173",
            "cookie": "wm_session=" + c.cookies["wm_session"],
            "x-csrf-token": c.headers["x-csrf-token"],
            "content-type": "application/json",
            "idempotency-key": "publish",
        }
        scope = {
            "type": "http",
            "method": "POST",
            "path": path + "/publish",
            "scheme": "http",
            "query_string": b"",
            "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        }
        sent = []

        async def receive():
            return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}

        async def send(event):
            sent.append(event["status"])
            raise OSError("synthetic lost response")

        with pytest.raises(OSError):
            await app(scope, receive, send)
        assert sent == [201]

    asyncio.run(send_and_drop())
    restarted = create_app(tmp_path / "test.db")
    it = login(restarted, "it_north")
    assert confirm(it, path, body).json()["version"] == 2
    assert post(it).json() == one
    assert facts(restarted) == ((2, one["version_id"]), [(1, "ready")], 4, 1)


def test_not_ready_and_stale_document_review(app, draft):
    c, one, path = draft
    unverified = {
        "confirm": True,
        "expected_version": 1,
        "generation": 1,
        "raw_sha256": "0" * 64,
        "review_sha256": "0" * 64,
        "effective_from": None,
        "effective_to": None,
    }
    assert confirm(c, path, unverified).json()["error"]["code"] == "INDEX_NOT_READY"
    old = checked(c, path)
    assert post(c, versions(one), REV, UPGRADED).status_code == 201
    assert confirm(c, path, old).json()["error"]["code"] == "VERSION_CONFLICT"
    assert confirm(c, path, dict(old, expected_version=2)).json()["error"]["code"] == "STALE_REVIEW"
    assert facts(app)[0] == (2, None)
    fresh = dict(preview(c, path)["review"], confirm=True)
    assert confirm(c, path, fresh).status_code == 201
    assert (
        post(c, versions(one), dict(REV, expected_version=3), RAW, key="after").status_code == 201
    )
    assert facts(app)[0] == (4, one["version_id"])
    assert confirm(c, path, fresh).json()["version"] == 3


def test_timeout_reclaim_without_restart(app, draft):
    c, _, path = draft
    from workmate.document_store import Access

    access = Access(c.cookies["wm_session"], c.headers["x-csrf-token"])
    vid = path.split("/")[-1]
    indexing.reserve(app.state.engine, access, vid, "build", 1)
    with transaction(app.state.engine, True) as db:
        sql(db, "UPDATE index_generation SET started=0")
    pending = preview(c, path)
    assert pending["index"]["status"] == "indexing" and pending["index"]["error"] is None
    assert pending["review"] is None and facts(app)[1:] == ([(1, "indexing")], 0, 0)
    assert build(c, path).json()["error"]["code"] == "INTERRUPTED"
    assert facts(app)[1:] == ([(1, "failed")], 0, 0)
    assert preview(c, path)["index"]["error"] == "INTERRUPTED"
    assert build(c, path, key="replacement").json()["generation"] == 2
    assert build(c, path).json()["error"]["code"] == "INTERRUPTED"
    assert facts(app) == ((1, None), [(1, "failed"), (2, "ready")], 4, 0)


def test_ignored_publication_insert_rolls_back(app, draft):
    c, _, path = draft
    body = checked(c, path)
    with transaction(app.state.engine, True) as db:
        sql(db, "CREATE TRIGGER omit BEFORE INSERT ON publication BEGIN SELECT RAISE(IGNORE); END")
    assert confirm(c, path, body).status_code == 503
    assert facts(app) == ((1, None), [(1, "ready")], 4, 0)


def test_generation_rejects_cross_version_chunk(app, draft):
    c, one, path = draft
    other = post(c, key="another").json()
    from workmate.document_store import Access

    access = Access(c.cookies["wm_session"], c.headers["x-csrf-token"])
    indexing.reserve(app.state.engine, access, one["version_id"], "build", 1)
    with transaction(app.state.engine, True) as db:
        foreign = sql(
            db, "SELECT id FROM chunk WHERE version_id=? AND ordinal=1", other["version_id"]
        ).scalar_one()
        with pytest.raises(IntegrityError):
            sql(
                db,
                "INSERT INTO index_entry VALUES(?,1,?,1,?)",
                one["version_id"],
                foreign,
                bytes(128),
            )
    assert preview(c, path)["index"]["status"] == "indexing"
    indexing.recover_indexes(app.state.engine)
