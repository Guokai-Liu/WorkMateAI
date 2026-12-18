"""Isolated loopback demo. No operator configuration or external services."""

import base64
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
MODES = {
    "--policy": (18161, "terminal_policy.md"),
    "--policy-pdf": (18163, "terminal_policy.pdf"),
    "--policy-docx": (18162, "terminal_policy.docx"),
    "--hybrid": (18164, "terminal_policy.pdf"),
    "--policy-agent": (18165, "terminal_policy.docx"),
}
MODE = sys.argv[1] if len(sys.argv) == 2 and sys.argv[1] in MODES else None
POLICY = MODE in ("--policy", "--policy-pdf", "--policy-docx")
HYBRID = MODE == "--hybrid"
POLICY_AGENT = MODE == "--policy-agent"
PORT, POLICY_FILE = MODES[MODE] if MODE else (18160, "terminal_policy.md")
URL = f"http://127.0.0.1:{PORT}"


def build(tree: Path) -> None:
    node = shutil.which("node")
    if not node:
        raise SystemExit("请安装 Node.js 24 并将 node 加入 PATH。")
    ui = tree / "frontend"
    ui.mkdir()
    for name in ("index.html", "package.json", "vite.config.ts", "tsconfig.json"):
        shutil.copyfile(ROOT / "frontend" / name, ui / name)
    (ui / "src").mkdir()
    for f in (ROOT / "frontend/src").iterdir():
        if f.is_symlink() or ".test." in f.name:
            continue
        if f.suffix in {".ts", ".tsx", ".css"}:
            shutil.copyfile(f, ui / "src" / f.name)
    (ui / "node_modules").symlink_to(ROOT / "frontend/node_modules")
    subprocess.run(
        [
            node,
            "node_modules/vite/bin/vite.js",
            "build",
            "--bypass-lock",
            "--logLevel",
            "error",
        ],
        cwd=ui,
        check=True,
    )


def seed(app) -> None:
    from fastapi.testclient import TestClient

    # isort: split
    from workmate.confirmations import RULE, SKU
    from workmate.db import transaction
    from workmate.store import sql

    # No app lifespan until both publications and database checks succeed.
    client = TestClient(app, base_url=URL, headers={"Origin": URL})

    def submit(path: str, **kwargs) -> dict:
        client.headers["Idempotency-Key"] = uuid4().hex
        response = client.post("/api/v1/" + path, **kwargs)
        response.raise_for_status()
        return response.json()

    try:
        client.headers["X-CSRF-Token"] = submit(
            "demo/sessions", json={"fixture_alias": "it_north"}
        )["csrf_token"]
        versions = {}
        for name, title, category in [
            (POLICY_FILE, "终端设备管理办法", "policy"),
            ("intranet.txt", "内网故障自查", "guide"),
        ]:
            meta = {
                "filename": name,
                "title": title,
                "category": category,
                "scope": "north",
            }
            encoded = base64.b64encode(json.dumps(meta).encode()).decode()
            data = submit(
                "documents",
                content=(ROOT / "data/seeds" / name).read_bytes(),
                headers={
                    "X-Document-Meta": encoded,
                    "Content-Type": "application/octet-stream",
                },
            )
            vid = versions[category] = data["version_id"]
            path = "document-versions/" + vid
            submit(path + "/reindex", json={"expected_version": 1})
            chunks = client.get("/api/v1/" + path + "/chunks")
            review = chunks.raise_for_status().json()["review"]
            submit(path + "/publish", json=dict(review, confirm=True))
    finally:
        client.close()
    with transaction(app.state.engine, True) as db:
        sql(db, "DELETE FROM session")
        sql(
            db,
            "INSERT INTO policy_rule VALUES(?,?,'第二条',36,?,1)",
            RULE,
            versions["policy"],
            SKU,
        )
        for asset, issued in (("D-1004", "2022-01-31"), ("D-1005", "2021-03-31")):
            sql(
                db,
                "INSERT INTO device VALUES(?,'lin','笔记本','云杉 13',?,'active')",
                asset,
                issued,
            )
            sql(
                db,
                "INSERT INTO device_event VALUES(?,1,'lin','issued',?,'seed')",
                asset,
                issued,
            )
        if (
            sql(db, "SELECT version_num FROM alembic_version").scalar_one() != "016"
            or sql(db, "PRAGMA foreign_keys").scalar() != 1
            or sql(db, "PRAGMA foreign_key_check").all()
            or sql(db, "PRAGMA integrity_check").scalar() != "ok"
        ):
            raise RuntimeError("fixture")


def serve(tree: Path, sock: socket.socket) -> None:
    import uvicorn
    from alembic import command
    from alembic.config import Config
    from fastapi.staticfiles import StaticFiles

    # isort: split
    from workmate import main
    from workmate.api import ORIGINS
    from workmate.provider import MockProvider

    os.chdir(ROOT / "backend")
    db = tree / "sandbox.db"
    cfg = Config("alembic.ini")
    cfg.attributes["database"] = db
    command.upgrade(cfg, "head")
    ORIGINS.clear()
    ORIGINS.add(URL)
    app = main.create_app(db, MockProvider())
    seed(app)
    if POLICY:
        os.environ.update(LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false")
        from workmate.policy_api import install_policy

        install_policy(app)
    if HYBRID:
        from workmate.hybrid import install_hybrid

        install_hybrid(app)
    if POLICY_AGENT:
        os.environ.update(LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false")
        from workmate.intern_api import install_intern

        install_intern(app)
    app.mount("/", StaticFiles(directory=tree / "frontend/dist", html=True))
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=PORT,
        proxy_headers=False,
        access_log=False,
        log_level="warning",
        timeout_graceful_shutdown=3,
    )
    server = uvicorn.Server(config)
    title = (
        "制度分析助手 · LangGraph 工具调用"
        if POLICY_AGENT
        else "离线混合检索 · Qdrant 本地"
        if HYBRID
        else "制度条件抽取"
        if POLICY
        else "离线模拟"
    )
    print(
        f"企知助手 · {title} · 新建虚构库 016 · {POLICY_FILE}\n"
        f"用新的隐私窗口访问 {URL} ，按 Ctrl+C 结束并清除本次临时库。"
    )
    server.run(sockets=[sock])
    if not server.started:
        raise RuntimeError("startup")


def stop(_signum, _frame) -> None:
    raise KeyboardInterrupt


def main() -> int:
    isolated = sys.flags.isolated and os.environ.get("WM_PROVIDER") == "mock"
    if (len(sys.argv) != 1 and MODE is None) or not isolated:
        return 2
    signal.signal(signal.SIGTERM, stop)
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", PORT))
            sock.listen()
        except OSError:
            message = f"无法独占回环端口 {PORT}，已停止。请勿接管已有服务。"
            print(message, file=sys.stderr)
            return 1
        with tempfile.TemporaryDirectory(prefix="wm-offline-", dir="/tmp") as root:
            tree = Path(root)
            os.environ.update(HOME=root, TMPDIR=root)
            tempfile.tempdir = root
            sys.path.insert(0, str(ROOT / "backend/src"))
            print("正在构建工作台并准备虚构样例…")
            build(tree)
            serve(tree, sock)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("演示已停止。")
    except Exception as exc:  # noqa: BLE001 - process boundary, sanitized failure only
        print(
            f"未能启动离线演示（{type(exc).__name__}）。请检查本地依赖与发布样例。",
            file=sys.stderr,
        )
        sys.exit(1)
