import socket

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from workmate.main import create_app

ORIGIN = "http://127.0.0.1:5173"


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("WM_PROVIDER", "mock")
    path = tmp_path / "test.db"
    cfg = Config("alembic.ini")
    cfg.attributes["database"] = path
    command.upgrade(cfg, "head")
    return create_app(path)


def login(app, alias="lin"):
    c = TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})
    result = c.post("/api/v1/demo/sessions", json={"fixture_alias": alias})
    assert result.status_code == 201
    c.headers["X-CSRF-Token"] = result.json()["csrf_token"]
    c.headers["Idempotency-Key"] = "first"
    return c


@pytest.fixture
def client(app):
    return login(app)


@pytest.fixture
def url(client):
    cid = client.post("/api/v1/conversations", json={}).json()["id"]
    return f"/api/v1/conversations/{cid}/messages"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("Unexpected external request")

    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
