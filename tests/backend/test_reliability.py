import asyncio
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import login
from sqlalchemy.exc import IntegrityError

from workmate.db import transaction
from workmate.provider import MockProvider, Part, Request
from workmate.runner import Runner, append, claim, finish, recover
from workmate.store import sql


def start(client, url, text="你好", key="k"):
    res = client.post(
        url, json={"text": text, "client_message_id": key}, headers={"Idempotency-Key": key}
    )
    assert res.status_code == 202
    return res.json()["run_id"]


def snap(c, rid):
    return c.get("/api/v1/runs/" + rid).json()


def execute(app, provider):
    engine = app.state.engine
    rid, messages = claim(engine, provider.identity)
    asyncio.run(
        Runner(engine, provider).execute(rid, Request(messages, "offline", asyncio.Event()))
    )
    return messages


@pytest.mark.parametrize(
    ("text", "error", "count"),
    [
        ("/429", "rate_limit", 2),
        ("/500", "server", 2),
        ("/error", "server", 1),
        ("/timeout", "timeout", 2),
        ("/length", "length", 1),
        ("/empty", "empty", 1),
        ("/blocked", "blocked", 1),
        ("/protocol", "protocol", 1),
    ],
)
def test_failure_isolation(app, client, url, text, error, count):
    rid = start(client, url, text)
    execute(app, MockProvider(0))
    result = snap(client, rid)
    assert result["error"] == result["finish_reason"] == error
    assert result["status"] == "failed" and result["attempts"] == count
    assert result["output_message_id"] is None
    assert len(client.get(url).json()["items"]) == 1
    start(client, url, "下一条", "two")
    assert execute(app, MockProvider(0)) == [("user", "下一条")]


def test_recover(app, client, url):
    engine = app.state.engine
    mode = app.state.identity
    done = start(client, url)
    execute(app, MockProvider(0))
    pending = start(client, url, key="same-text")
    recover(engine, mode)
    assert snap(client, pending)["status"] == "queued"
    assert claim(engine, mode)[0] == pending
    recover(engine, mode)
    assert snap(client, pending)["status"] == "interrupted"
    assert snap(client, done)["status"] == "completed"
    rid = start(client, url, key="new")
    recover(engine, ("real", "gemini", "test", "other"))
    assert snap(client, rid)["error"] == "mode_changed"
    assert claim(engine, mode) is None
    assert len(client.get(url).json()["items"]) == 4


def test_competing_writers(app, client, url):
    engine = app.state.engine
    rid = start(client, url)
    claim(engine, app.state.identity)
    append(engine, rid, "最后一段")
    barrier = threading.Barrier(2)

    def end(reason):
        barrier.wait(timeout=3)
        with transaction(engine, True) as db:
            return finish(db, rid, reason)

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(end, ["stop", "cancelled"])) == 1
    assert not append(engine, rid, "迟到")
    final = snap(client, rid)
    events = client.get(f"/api/v1/runs/{rid}/events").text
    assert events.count("event: run.completed") + events.count("event: run.cancelled") == 1
    assert len(client.get(url).json()["items"]) == (2 if final["status"] == "completed" else 1)


def test_active_index_and_atomic_rollback(app, client, url):
    rid = start(client, url)
    engine = app.state.engine
    with pytest.raises(IntegrityError), transaction(engine, True) as db:
        cid = sql(db, "SELECT conversation_id FROM agent_run WHERE id=?", rid).scalar()
        sql(db, "INSERT INTO message VALUES('another',?,2,'user','x','dup','today')", cid)
        sql(
            db,
            """INSERT INTO agent_run(id,conversation_id,input_message_id,status,
        provider_mode,provider_name,model_alias,config_id,created_at) VALUES('2',?,'another','running','mock','a','b','c',0)""",
            cid,
        )
    assert len(client.get(url).json()["items"]) == 1
    with transaction(engine, True) as db:
        sql(
            db,
            "CREATE TRIGGER broken BEFORE INSERT ON run_event BEGIN SELECT RAISE(ABORT,'test'); END",
        )
    assert client.post(f"/api/v1/runs/{rid}/cancel").status_code == 503
    assert snap(client, rid)["status"] == "queued"
    second = client.post(
        "/api/v1/conversations", json={}, headers={"Idempotency-Key": "new"}
    ).json()["id"]
    assert (
        client.post(
            f"/api/v1/conversations/{second}/messages",
            json={"text": "x", "client_message_id": "test"},
        ).status_code
        == 503
    )
    with transaction(engine) as db:
        assert sql(db, "SELECT count(*) FROM message").scalar() == 1
        assert sql(db, "SELECT count(*) FROM agent_run").scalar() == 1


def test_sse_replay_and_expiry(app, client, url):
    rid = start(client, url)
    engine = app.state.engine
    path = f"/api/v1/runs/{rid}"
    claim(engine, app.state.identity)
    append(engine, rid, "片段👋")
    s = snap(client, rid)
    assert s["last_seq"] == 3 and s["partial_text"] == "片段👋"
    append(engine, rid, "继续\n。")
    with transaction(engine, True) as db:
        finish(db, rid, "stop")
    stream = client.get(path + "/events?after=0", headers={"Last-Event-ID": "3"}).text
    pieces = [
        json.loads(line[6:])["payload"].get("text", "")
        for line in stream.splitlines()
        if line.startswith("data: ")
    ]
    assert s["partial_text"] + "".join(pieces) == client.get(url).json()["items"][-1]["text"]
    with transaction(engine, True) as db:
        sql(db, "UPDATE run_event SET created_at=0")
    assert client.get(path + "/events").status_code == 410
    assert client.get(path + "/events?after=900").status_code == 422
    assert snap(client, rid)["partial_text"] == "片段👋继续\n。"


def test_isolation_cancel_and_logs(app, client, url, caplog):
    caplog.set_level(logging.INFO, logger="workmate")
    secret = "SYNTHETIC_PRIVATE_MARK"
    rid = start(client, url, secret)
    path = f"/api/v1/runs/{rid}"
    other = login(app, "chen")
    for endpoint in (path, path + "/events"):
        assert other.get(endpoint).status_code == 404
    assert other.post(path + "/cancel").status_code == 404
    assert client.post(path + "/cancel").status_code == 200
    assert client.post(path + "/cancel").status_code == 200
    start(client, url, key="two")
    assert execute(app, MockProvider(0)) == [("user", "你好")]
    assert any(r.name == "workmate" for r in caplog.records)
    assert secret not in caplog.text and client.headers["X-CSRF-Token"] not in caplog.text


def test_validation(client, url):
    for text, status in [("  ", 422), ("a" * 4001, 413)]:
        assert client.post(url, json={"text": text, "client_message_id": "x"}).status_code == status


def test_timeout_and_exact_attempts(app, client, url):
    class Slow(MockProvider):
        calls = 0

        async def stream(self, req):
            self.calls += 1
            await asyncio.sleep(1)
            yield Part(finish="stop")

    slow = Slow()
    rid = start(client, url)
    assert start(client, url, key="k") == rid
    engine = app.state.engine
    _, messages = claim(engine, slow.identity)
    asyncio.run(
        Runner(engine, slow).execute(
            rid, Request(messages, "offline", asyncio.Event(), timeout=0.01)
        )
    )
    assert slow.calls == snap(client, rid)["attempts"] == 2
    assert snap(client, rid)["error"] == "timeout"


def test_racing_distinct_messages(app, client, url):
    barrier = threading.Barrier(2)

    def attempt(key):
        c = login(app)
        barrier.wait(timeout=3)
        return c.post(
            url,
            json={"text": "同样内容", "client_message_id": key},
            headers={"Idempotency-Key": key},
        ).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(attempt, ["a", "b"])) == [202, 409]
    assert len(client.get(url).json()["items"]) == 1


def test_real_task_never_replayed(app, client, url):
    engine = app.state.engine
    rid = start(client, url)
    with transaction(engine, True) as db:
        sql(db, "UPDATE agent_run SET provider_mode='real'")
    simulated_identity = ("real", *app.state.identity[1:])
    recover(engine, simulated_identity)
    assert snap(client, rid)["status"] == "interrupted"
    assert claim(engine, simulated_identity) is None


def test_exact_failover_and_replay(app, client, url):
    class Counting(MockProvider):
        attempts = 0

        async def stream(self, req):
            self.attempts += 1
            if self.attempts == 1:
                yield Part(finish="server")
            else:
                yield Part("恢复", finish="stop")

    counter = Counting()
    rid = start(client, url)
    execute(app, counter)
    assert start(client, url) == rid
    assert snap(client, rid)["status"] == "completed"
    assert counter.attempts == snap(client, rid)["attempts"] == 2


def test_authenticated_event_revocation(app, client, url):
    from workmate.api import COOKIE
    from workmate.events import batch
    from workmate.store import Problem

    rid = start(client, url)
    cookie = client.cookies.get(COOKIE)
    assert batch(app.state.engine, cookie, rid, 0)[0]
    client.post("/api/v1/demo/sessions", json={"fixture_alias": "chen"})
    with pytest.raises(Problem) as lost:
        batch(app.state.engine, cookie, rid, 1)
    assert lost.value.status == 401
    assert client.get(url).status_code == 404
