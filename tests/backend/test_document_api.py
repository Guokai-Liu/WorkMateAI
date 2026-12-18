import asyncio
import base64
import json
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier, Event

import pytest
from alembic import command
from alembic.config import Config
from conftest import ORIGIN, login
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from test_reliability import execute, start

from workmate import document_api as api
from workmate.db import transaction
from workmate.documents import MAX_BYTES
from workmate.main import create_app
from workmate.provider import MockProvider
from workmate.store import sql

ROOT = "/api/v1/documents"
ME = "/api/v1/me"
LOGIN = "/api/v1/demo/sessions"
SEEDS = Path(__file__).resolve().parents[2] / "data/seeds"
RAW = (SEEDS / "terminal_policy.md").read_bytes()
UPGRADED = (
    RAW.decode()
    .replace("36 个日历月（三年）", "48 个日历月（四年）")
    .replace("36 个日历月", "48 个日历月")
    .replace("满三年", "满四年")
    .encode()
)
CREATE = {"filename": "终端.md", "title": "虚构设备", "category": "policy", "scope": "north"}
REV = {"filename": "终端.md", "expected_version": 1}
TABLES = ("document", "document_version", "chunk", "document_original", "document_receipt")


def counts(app):
    with transaction(app.state.engine) as db:
        assert sql(db, "PRAGMA foreign_keys").scalar() == 1
        assert not sql(db, "PRAGMA foreign_key_check").all()
        assert sql(db, "PRAGMA integrity_check").scalar() == "ok"
        return tuple(sql(db, f"SELECT count(*) FROM {t}").scalar() for t in TABLES)


def headers(meta, key="first"):
    return {
        "X-Document-Meta": base64.b64encode(json.dumps(meta, ensure_ascii=False).encode()).decode(),
        "Content-Type": "application/octet-stream",
        "Idempotency-Key": key,
    }


def post(c, path=ROOT, meta=CREATE, raw=RAW, key="first", **other):
    res = c.post(path, headers={**headers(meta, key), **other}, content=raw)
    assert res.headers["cache-control"] == "no-store"
    if res.status_code >= 400:
        assert res.json()["request_id"] == res.headers["x-request-id"]
    return res


def versions(receipt):
    return ROOT + "/" + receipt["document_id"] + "/versions"


@pytest.fixture
def north(app):
    return login(app, "it_north")


def test_ingest_history_and_raw_ranges(app, north, client, url):
    r = post(north)
    assert r.status_code == 201
    one = r.json()
    txt = (SEEDS / "intranet.txt").read_bytes()
    guide = post(
        north, meta=dict(CREATE, filename="网络.txt", category="guide"), raw=txt, key="guide"
    )
    assert guide.status_code == 201
    path = versions(one)
    two = post(north, path, REV, UPGRADED).json()
    assert two["version"] == two["revision"] == 2
    assert one["status"] == two["status"] == "draft"
    assert counts(app) == (2, 3, 12, 3, 3)
    versions_page = north.get(path).json()["items"]
    assert [x["id"] for x in versions_page] == [two["version_id"], one["version_id"]]
    assert all(
        x["status"] == "draft" and x["rule"] == "text-v2:400:60" and x["chunk_count"] == 4
        for x in versions_page
    )
    with transaction(app.state.engine) as db:
        assert (
            sql(db, "SELECT count(*) FROM document WHERE active_version_id IS NOT NULL").scalar()
            == 0
        )
        for result, raw in ((one, RAW), (two, UPGRADED), (guide.json(), txt)):
            vid = result["version_id"]
            stored, digest, rule = sql(
                db,
                """SELECT o.content,v.raw_sha256,v.rule FROM document_original o
                  JOIN document_version v ON o.version_id=v.id AND o.document_id=v.document_id WHERE v.id=?""",
                vid,
            ).one()
            assert stored == raw and digest == sha256(raw).hexdigest() and rule == "text-v2:400:60"
            chunks = (
                sql(db, "SELECT * FROM chunk WHERE version_id=? ORDER BY ordinal", vid)
                .mappings()
                .all()
            )
            assert len(chunks) == 4
            for i, c in enumerate(chunks, 1):
                assert c["ordinal"] == i and c["document_id"] == result["document_id"]
                assert c["text"] == stored[c["byte_start"] : c["byte_end"]].decode()
                assert c["text"] == stored.decode()[c["source_start"] : c["source_end"]]
                assert c["text"] == stored.decode()[c["start"] : c["end"]]
                assert sha256(c["text"].encode()).hexdigest() == c["text_sha256"]
                assert json.loads(c["headings"])
            if raw != txt:
                clause = chunks[2]
                assert (clause["first_paragraph"], clause["last_paragraph"]) == (5, 8)
                for phrase in (
                    "满 36 个日历月" if raw == RAW else "满 48 个日历月",
                    "不得重复申请。",
                    "申请由 IT 审核",
                ):
                    offset = clause["byte_start"] + clause["text"].encode().index(phrase.encode())
                    assert stored[offset : offset + len(phrase.encode())].decode() == phrase
    start(client, url, "虚构问句")
    assert execute(app, MockProvider(0)) == [("user", "虚构问句")]


def test_authority_before_replay_and_pagination(app, north, client):
    one = post(north).json()
    path = versions(one)
    s = login(app, "it_south")
    assert client.get(ME).json()["role"] == "employee"
    assert north.get(ME).json()["role"] == "it"
    assert s.get(ROOT).json() == {"items": [], "next_cursor": None}
    assert post(s).status_code == 404
    assert s.get(ROOT + "?cursor=" + one["document_id"]).status_code == 404
    for c, status in [(client, 403), (s, 404)]:
        for target in (path, ROOT + "/" + "0" * 32 + "/versions"):
            for r in (c.get(target), post(c, target, REV)):
                assert (
                    r.status_code == status
                    and "虚构设备" not in r.text
                    and one["version_id"] not in r.text
                )
    assert client.get(ROOT).status_code == post(client).status_code == 403
    local = post(s, meta=dict(CREATE, scope="south")).json()
    assert local["document_id"] != one["document_id"]
    assert counts(app) == (2, 2, 8, 2, 2)
    with transaction(app.state.engine, True) as db:
        sql(db, "DELETE FROM document_grant WHERE employee_id='it_north'")
        sql(db, "INSERT INTO document_grant VALUES('it_north','south')")
    assert north.get(path).status_code == post(north, path, REV).status_code == 404
    assert (
        post(north).status_code == post(north, meta=dict(CREATE, scope="south")).status_code == 404
    )
    assert [x["id"] for x in north.get(ROOT).json()["items"]] == [local["document_id"]]
    with transaction(app.state.engine, True) as db:
        sql(db, "DELETE FROM document_grant WHERE employee_id='it_north'")
        sql(db, "DELETE FROM it_staff WHERE employee_id='it_north'")
    assert north.get(ME).json()["role"] == "employee"
    assert north.get(ROOT).status_code == post(north).status_code == 403


def test_session_switch_logout_and_disabled(app, north):
    token = north.headers["x-csrf-token"]
    assert (
        north.post(
            LOGIN, json={"fixture_alias": "chen"}, headers={"X-CSRF-Token": "bad"}
        ).status_code
        == 403
    )
    assert north.get(ME).json()["role"] == "it"
    assert north.post(LOGIN, json={"fixture_alias": "chen"}).json()["role"] == "employee"
    assert post(north, **{"X-CSRF-Token": token}).status_code == 403
    assert north.get(ROOT).status_code == 403
    other = login(app, "it_north")
    assert other.delete(LOGIN + "/current").status_code == 204
    for c in (other, TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})):
        assert c.get(ROOT).status_code == post(c).status_code == 401
    expired = login(app, "it_north")
    with transaction(app.state.engine, True) as db:
        sql(db, "UPDATE session SET expires=0")
    assert expired.get(ROOT).status_code == post(expired).status_code == 401
    disabled = login(app, "it_north")
    with transaction(app.state.engine, True) as db:
        sql(db, "UPDATE employee SET active=0 WHERE id='it_north'")
    assert (
        disabled.get(ME).status_code
        == disabled.get(ROOT).status_code
        == post(disabled).status_code
        == 401
    )
    assert counts(app) == (0,) * 5


@pytest.mark.parametrize(
    "bad,status",
    [
        ({"Origin": "http://other.invalid"}, 403),
        ({"Host": "other.invalid"}, 403),
        ({"Sec-Fetch-Site": "cross-site"}, 403),
        ({"X-CSRF-Token": "wrong"}, 403),
        ({"Idempotency-Key": "bad key"}, 422),
        ({"X-Document-Meta": "%%%%"}, 422),
        ({"X-Document-Meta": "x" * 4097}, 422),
        ({"Content-Type": "multipart/form-data"}, 415),
        ({"Content-Encoding": "gzip"}, 415),
        ({"X-Document-Meta": base64.b64encode(b'{"filename":"x","filename":"y"}').decode()}, 422),
    ],
)
def test_write_headers(app, north, bad, status):
    assert post(north, **bad).status_code == status
    assert counts(app) == (0,) * 5


@pytest.mark.parametrize(
    "field,value",
    [
        ("actor", "it_south"),
        ("role", "it"),
        ("owner_id", "lin"),
        ("scope", "all"),
        ("category", "x"),
        ("title", " "),
        ("title", "x" * 121),
        ("filename", "x\n.md"),
        ("expected_version", 1),
        ("effective_from", "2026-03-01"),
        ("effective_from", "2026-02-30T00:00:00Z"),
        ("effective_to", "2026-01-01T00:00:00+08:00"),
        ("effective_to", "2026-01-01T00:00:00Z"),
    ],
)
def test_strict_metadata(north, field, value):
    meta = dict(CREATE, effective_from="2026-01-01T00:00:00Z")
    meta[field] = value
    assert post(north, meta=meta).status_code == 422


@pytest.mark.parametrize(
    "filename,raw,status",
    [
        ("../x.md", RAW, 422),
        ("x.pdf", RAW, 415),
        ("x.txt", b"\xff", 415),
        ("x.md", b"PK\x03\x04", 415),
        ("x.md", b"\0", 415),
        ("x.md", b"", 422),
        ("x.md", b"x" * 340061, 422),
        ("x.md", b"x" * (MAX_BYTES + 1), 413),
    ],
    ids=["path", "extension", "encoding", "archive", "binary", "empty", "1001", "oversize"],
)
def test_file_rejections(app, north, filename, raw, status):
    assert post(north, meta=dict(CREATE, filename=filename), raw=raw).status_code == status
    assert counts(app) == (0,) * 5


def test_paging_and_replay_after_lost_response(app, north, tmp_path):
    first = post(north).json()
    path = versions(first)
    another = post(north, key="other").json()
    page = north.get(ROOT + "?limit=1").json()
    assert page["items"][0]["id"] == page["next_cursor"] == another["document_id"]
    # Simulate receipt loss: commit via HTTP, discard reply, restart and use stale version 1.
    assert post(north, path, REV, UPGRADED).status_code == 201
    restarted = login(create_app(tmp_path / "test.db"), "it_north")
    recovered = post(restarted, path, dict(REV, effective_to=None), UPGRADED)
    assert recovered.status_code == 201 and recovered.json()["revision"] == 2
    assert post(restarted).json() == first
    assert post(north, path, REV, UPGRADED, key="stale").status_code == 409
    assert post(north, path, REV, RAW).status_code == 409
    assert post(north, path, dict(REV, expected_version=2), UPGRADED).status_code == 409
    assert (
        post(north, path, dict(REV, effective_from="2027-01-01T00:00:00Z"), UPGRADED).status_code
        == 409
    )
    assert post(north, meta=dict(CREATE, title="改名")).status_code == 409
    assert post(north, meta=dict(CREATE, filename="另名.md")).status_code == 409
    assert post(north, raw=UPGRADED).status_code == 409
    for v in [0, -1, True, 1.0, "2", None, 2**63]:
        assert post(north, path, dict(REV, expected_version=v)).status_code == 422
    assert post(north, path, dict(REV, scope="north")).status_code == 422
    assert post(north, versions(another), REV).status_code == 201
    result = north.get(ROOT + "?cursor=" + page["next_cursor"]).json()
    assert [r["id"] for r in result["items"]] == [first["document_id"]]
    current = north.get(path + "?limit=1").json()
    assert current["next_cursor"] == recovered.json()["version_id"]
    old = north.get(path + "?cursor=" + current["next_cursor"]).json()
    assert old["items"][0]["id"] == first["version_id"] and old["next_cursor"] is None
    assert north.get(path + "?cursor=" + another["version_id"]).status_code == 404
    assert north.get(path + "?limit=101").status_code == 422
    for item in (current["items"][0], result["items"][0], first):
        assert not {"text", "content", "path", "original_id", "storage_key", "chunks"} & item.keys()
    assert counts(app) == (2, 4, 16, 4, 4)


def test_frozen_rows_and_ownership(app, north):
    one = post(north).json()
    two = post(north, key="other").json()
    with transaction(app.state.engine, True) as db:
        for table in TABLES[1:]:
            with pytest.raises(IntegrityError):
                sql(db, f"DELETE FROM {table}")
            with pytest.raises(IntegrityError):
                sql(db, f"UPDATE {table} SET document_id=document_id")
        with pytest.raises(IntegrityError):
            sql(
                db,
                "UPDATE document SET active_version_id=? WHERE id=?",
                two["version_id"],
                one["document_id"],
            )
        with pytest.raises(IntegrityError):
            sql(
                db,
                """INSERT INTO chunk SELECT 'foreign',?,version_id,77,headings,first_paragraph,
             last_paragraph,start,end,source_start,source_end,byte_start,byte_end,text,text_sha256
             FROM chunk WHERE version_id=? LIMIT 1""",
                two["document_id"],
                one["version_id"],
            )
        with pytest.raises(IntegrityError):
            sql(
                db,
                "UPDATE document SET active_version_id=?,version=2 WHERE id=?",
                one["version_id"],
                one["document_id"],
            )
    from test_publication import checked, confirm, endpoint

    path = endpoint(one)
    assert confirm(north, path, checked(north, path)).status_code == 201
    res = post(
        north, versions(one), dict(REV, expected_version=2, effective_to="2028-01-01T00:00:00Z")
    )
    assert res.json()["revision"] == 2 and res.json()["version"] == 3
    with transaction(app.state.engine) as db:
        assert (
            sql(
                db, "SELECT active_version_id FROM document WHERE id=?", one["document_id"]
            ).scalar()
            == one["version_id"]
        )
        assert sql(db, "SELECT count(DISTINCT id) FROM document_original").scalar() == 3
    assert counts(app) == (2, 3, 12, 3, 3)


@pytest.mark.parametrize("mode", ["same-create", "same-revise", "conflict-key", "conflict-version"])
def test_concurrent_transactions(app, monkeypatch, mode):
    clients = [login(app, "it_north") for _ in range(2)]
    creating = mode == "same-create"
    path = ROOT if creating else versions(post(clients[0]).json())
    gate = Barrier(2)
    commit = api.commit

    def both_ready(*args):
        gate.wait(timeout=5)
        return commit(*args)

    monkeypatch.setattr(api, "commit", both_ready)

    def write(i):
        return post(
            clients[i],
            path,
            CREATE if creating else REV,
            UPGRADED if i and mode == "conflict-key" else RAW,
            key=str(i) if mode == "conflict-version" else "same",
        )

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(write, [0, 1])
    if mode.startswith("same"):
        assert a.status_code == b.status_code == 201 and a.json() == b.json()
    else:
        assert sorted([a.status_code, b.status_code]) == [201, 409]
        loser = a if a.status_code == 409 else b
        assert loser.json()["error"]["code"] == (
            "KEY_CONFLICT" if mode == "conflict-key" else "VERSION_CONFLICT"
        )
    assert counts(app) == ((1, 1, 4, 1, 1) if creating else (1, 2, 8, 2, 2))


@pytest.mark.parametrize(
    "table,condition",
    [("chunk", "WHEN NEW.ordinal=3"), ("document_receipt", ""), ("document_original", "")],
)
def test_fault_rolls_back_revision(app, north, table, condition, caplog):
    first = post(north).json()
    path = versions(first)
    with transaction(app.state.engine, True) as db:
        sql(
            db,
            f"""CREATE TRIGGER injection BEFORE INSERT ON {table} {condition}
                   BEGIN SELECT RAISE(ABORT,'synthetic-private-value'); END""",
        )
    res = post(north, path, REV, UPGRADED)
    assert res.status_code == 503 and res.json()["error"]["code"] == "STORAGE"
    for secret in (
        "synthetic-private-value",
        "48 个日历月",
        headers(REV)["X-Document-Meta"],
        north.headers["X-CSRF-Token"],
        str(app.state.engine.url.database),
    ):
        assert secret not in res.text + caplog.text
    assert counts(app) == (1, 1, 4, 1, 1)
    assert north.get(ROOT).json()["items"][0]["version"] == 1
    with transaction(app.state.engine, True) as db:
        sql(db, "DROP TRIGGER injection")
    assert post(north, path, REV, UPGRADED).json()["revision"] == 2


def test_multiconnection_write_lock(app, north):
    with transaction(app.state.engine, True) as blocker:
        assert sql(blocker, "PRAGMA busy_timeout").scalar() == 5000
        res = post(north)
        assert res.status_code == 503 and res.json()["error"]["code"] == "STORAGE"
        assert north.get(ROOT).json()["items"] == []
    assert counts(app) == (0,) * 5
    assert post(north).status_code == 201


def test_migration_empty_and_guarded_downgrade(app, north, tmp_path):
    cfg = Config("alembic.ini")
    cfg.attributes["database"] = tmp_path / "test.db"

    def state():
        with transaction(app.state.engine) as db:
            return sql(db, "SELECT version_num FROM alembic_version").scalar()

    assert state() == "016"
    command.downgrade(cfg, "014")
    assert state() == "014"
    command.downgrade(cfg, "013")
    assert state() == "013"
    command.downgrade(cfg, "012")
    assert state() == "012"
    command.downgrade(cfg, "011")
    assert state() == "011"
    command.downgrade(cfg, "010")
    assert state() == "010"
    command.downgrade(cfg, "009")
    assert state() == "009"
    command.downgrade(cfg, "008")
    assert state() == "008"
    command.downgrade(cfg, "007")
    assert state() == "007"
    command.downgrade(cfg, "006")
    assert state() == "006"
    command.downgrade(cfg, "005")
    assert state() == "005"
    command.downgrade(cfg, "004")
    assert state() == "004"
    command.downgrade(cfg, "003")
    assert state() == "003"
    assert counts(app) == (0,) * 5
    assert north.delete(LOGIN + "/current").status_code == 204
    command.downgrade(cfg, "002")
    assert state() == "002"
    command.upgrade(cfg, "003")
    assert post(login(app, "it_north")).status_code == 201
    with pytest.raises(RuntimeError, match="backup"):
        command.downgrade(cfg, "002")
    assert state() == "003" and counts(app) == (1, 1, 4, 1, 1)
    command.upgrade(cfg, "004")
    assert state() == "004" and counts(app) == (1, 1, 4, 1, 1)
    command.upgrade(cfg, "005")
    assert state() == "005" and counts(app) == (1, 1, 4, 1, 1)
    command.upgrade(cfg, "006")
    assert state() == "006" and counts(app) == (1, 1, 4, 1, 1)
    command.upgrade(cfg, "007")
    assert state() == "007" and counts(app) == (1, 1, 4, 1, 1)
    command.upgrade(cfg, "008")
    assert state() == "008" and counts(app) == (1, 1, 4, 1, 1)
    for version in ("009", "009", "010", "011", "012", "013", "014", "015", "016", "head", "head"):
        command.upgrade(cfg, version)
        assert state() == ("016" if version == "head" else version) and counts(app) == (
            1,
            1,
            4,
            1,
            1,
        )
        with transaction(app.state.engine) as db:
            if version in ("011", "012", "013", "014", "015", "016", "head"):
                assert sql(db, "SELECT count(*) FROM inventory").scalar() == 4
                assert sql(db, "SELECT count(*) FROM application").scalar() == 3
            if version != "009":
                assert sql(db, "SELECT count(*) FROM ticket").scalar() == 3
                assert sql(db, "SELECT count(*) FROM ticket_event").scalar() == 3
            assert sql(db, "SELECT count(*) FROM device").scalar() == 4
            assert not sql(db, "PRAGMA foreign_key_check").all()
            assert sql(db, "PRAGMA integrity_check").scalar() == "ok"
    command.downgrade(cfg, "008")
    assert state() == "008" and counts(app) == (1, 1, 4, 1, 1)


def test_process_timeout_reaps_before_response(app, north, tmp_path, monkeypatch):
    slow = tmp_path / "slow.py"
    slow.write_text("import time\ntime.sleep(30)\n")
    children = []
    popen = api.subprocess.Popen

    def track(*a, **kw):
        child = popen(*a, **kw)
        children.append(child)
        return child

    with monkeypatch.context() as m:
        m.setattr(api, "WORKER", slow)
        m.setattr(api, "TIME_LIMIT", 0.15)
        m.setattr(api.subprocess, "Popen", track)
        res = post(north)
        assert res.status_code == 504 and res.json()["error"]["code"] == "PARSE_TIMEOUT"
        assert len(children) == 1 and children[0].returncode is not None
    time.sleep(0.2)
    assert counts(app) == (0,) * 5
    assert post(north).status_code == 201


def test_recheck_after_parse_and_busy_limit(app, north, client, monkeypatch):
    gate = Barrier(3)
    resume = Event()
    parse = api.parse

    def pause(*a):
        parsed = parse(*a)
        gate.wait(timeout=5)
        assert resume.wait(5)
        return parsed

    monkeypatch.setattr(api, "parse", pause)
    other = login(app, "it_north")
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(post, c) for c in (north, other)]
        gate.wait(timeout=5)
        try:
            assert post(login(app, "it_north")).status_code == 503
            assert client.post("/api/v1/conversations", json={}).status_code == 201
            assert other.delete(LOGIN + "/current").status_code == 204
            with transaction(app.state.engine, True) as db:
                sql(db, "DELETE FROM document_grant")
        finally:
            resume.set()
        assert [j.result().status_code for j in jobs] == [404, 401]
    assert counts(app) == (0,) * 5


async def stream(app, c, blocks, *, extra=None, action=None, meta=CREATE, target=ROOT):
    """Drive the real ASGI stack, without the TestClient buffering a request iterator."""
    h = {
        "Host": "127.0.0.1:5173",
        "Origin": ORIGIN,
        "Cookie": "wm_session=" + c.cookies["wm_session"],
        "X-CSRF-Token": c.headers["X-CSRF-Token"],
        **headers(meta),
        **(extra or {}),
    }
    scope = {
        "type": "http",
        "method": "POST",
        "path": target,
        "scheme": "http",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in h.items() if v is not None],
    }
    reads = []
    sent = []

    async def receive():
        n = len(reads)
        if n == len(blocks):
            await asyncio.Event().wait()
        reads.append(n)
        if action and n == 1:
            await action()
        block = blocks[n]
        if block is None:
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": block, "more_body": n < len(blocks) - 1}

    async def send(event):
        sent.append(event)

    await asyncio.wait_for(app(scope, receive, send), 4)
    return sent[0]["status"], len(reads)


@pytest.mark.parametrize(
    "field,value,status",
    [
        ("Content-Length", "1", 400),
        ("Content-Length", "99", 400),
        ("Content-Length", "-1", 400),
        ("Content-Length", str(MAX_BYTES + 1), 413),
        ("Idempotency-Key", None, 422),
        ("X-CSRF-Token", None, 403),
        ("Origin", None, 403),
    ],
)
def test_early_rejection(app, north, field, value, status):
    actual, n = asyncio.run(stream(app, north, [b"xx"], extra={field: value}))
    assert actual == status
    assert n == (1 if value in ("1", "99") else 0)
    assert counts(app) == (0,) * 5


def test_stream_limit_mapping_and_early_stop(app, north, client):
    head = b"\xef\xbb\xbf" + "甲\r\n乙".encode()
    raw = head + b"\n" * (MAX_BYTES - len(head))
    assert asyncio.run(stream(app, client, [raw])) == (403, 0)
    assert asyncio.run(stream(app, north, [raw, b"x", b"never"])) == (413, 2)
    assert counts(app) == (0,) * 5
    assert asyncio.run(stream(app, north, [raw[:4], raw[4:7], raw[7:]])) == (201, 3)
    with transaction(app.state.engine) as db:
        assert sql(db, "SELECT content FROM document_original").scalar() == raw
        assert sql(db, "SELECT byte_count FROM document_version").scalar() == MAX_BYTES
        assert tuple(
            sql(
                db, "SELECT start,end,source_start,source_end,byte_start,byte_end,text FROM chunk"
            ).one()
        ) == (0, 3, 1, 5, 3, len(head), "甲\n乙")
    one = north.get(ROOT).json()["items"][0]
    assert post(north, ROOT + "/" + one["id"] + "/versions", REV, raw).status_code == 201
    assert counts(app) == (1, 2, 2, 2, 2)


def test_timeout_disconnect_and_revoke_midstream(app, north, monkeypatch):
    assert asyncio.run(stream(app, north, [b"x", None])) == (400, 2)

    async def stall():
        await asyncio.sleep(1)

    with monkeypatch.context() as m:
        m.setattr(api, "READ_SECONDS", 0.05)
        assert asyncio.run(stream(app, north, [b"x", b"y"], action=stall)) == (408, 2)

    async def revoke():
        with transaction(app.state.engine, True) as db:
            sql(db, "DELETE FROM document_grant")

    assert asyncio.run(stream(app, north, [b"x", b"y"], action=revoke)) == (404, 2)
    assert counts(app) == (0,) * 5


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", ROOT + "/"),
        ("POST", ROOT + "-preview"),
        ("POST", ROOT + "/a/versions/"),
        ("PUT", ROOT),
        ("GET", ROOT),
        ("POST", "/api/v1/conversations"),
        ("POST", "/api/v1/conversations/x/messages"),
    ],
)
def test_no_size_exception_elsewhere(north, method, path):
    assert north.request(method, path, content=b"x" * 65537).status_code == 413


def test_chat_worker_continues_while_parsing(app, north, monkeypatch):
    # A single TestClient context keeps both requests and the dispatcher on one ASGI loop.
    parsing = Event()
    resume = Event()
    original = api.parse

    def hold(*args):
        parsing.set()
        assert resume.wait(8)
        return original(*args)

    monkeypatch.setattr(api, "parse", hold)
    with north, ThreadPoolExecutor(1) as pool:
        try:
            req = pool.submit(post, north)
            assert parsing.wait(3)
            cid = north.post("/api/v1/conversations", json={}).json()["id"]
            path = f"/api/v1/conversations/{cid}/messages"
            rid = start(north, path, "虚构背景任务")
            assert north.get("/api/v1/health").status_code == 200
            final = north.get(f"/api/v1/runs/{rid}/events")
            assert "run.completed" in final.text and not req.done()
            assert counts(app) == (0,) * 5
        finally:
            resume.set()
        assert req.result().status_code == 201


def test_exact_chunk_limit_and_filename_is_only_a_label(app, north, tmp_path):
    r = post(north, meta=dict(CREATE, filename="apply.txt"), raw=b"x" * 340060)
    assert r.status_code == 201 and r.json()["chunk_count"] == 1000
    assert counts(app) == (1, 1, 1000, 1, 1)
    assert not (tmp_path / "apply.txt").exists()
    with transaction(app.state.engine) as db:
        assert sql(db, "SELECT count(DISTINCT id) FROM chunk").scalar() == 1000
        assert sql(db, "SELECT count(DISTINCT text_sha256) FROM chunk").scalar() == 1
        assert sql(db, "SELECT end FROM chunk WHERE ordinal=1000").scalar() == 340060


def test_distinct_scope_same_bytes_do_not_share_identity(app, north):
    south = login(app, "it_south")
    a = post(north).json()
    b = post(south, meta=dict(CREATE, scope="south")).json()
    assert a["document_id"] != b["document_id"] and a["version_id"] != b["version_id"]
    assert post(south, versions(a), REV).status_code == 404
    assert north.get(versions(b)).status_code == 404
    with transaction(app.state.engine) as db:
        assert sql(db, "SELECT count(DISTINCT raw_sha256) FROM document_version").scalar() == 1
        assert sql(db, "SELECT count(DISTINCT id) FROM document_original").scalar() == 2
        assert sql(db, "SELECT count(DISTINCT id) FROM chunk").scalar() == 8
    c = post(north, key="next", raw=UPGRADED).json()
    assert c["document_id"] != a["document_id"]
    assert counts(app) == (3, 3, 12, 3, 3)
