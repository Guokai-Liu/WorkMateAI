"""Offline intranet snapshot trial. One local stdio peer per explicit MCP read."""

import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path

VERSION = "2025-06-18"
NAME = "get_service_status"
LIMIT = 4096
TIMEOUT = 3.0
TOOL = {
    "name": NAME,
    "inputSchema": {
        "type": "object",
        "properties": {"service": {"type": "string", "enum": ["intranet"]}},
        "required": ["service"],
        "additionalProperties": False,
    },
}
INFO = {"name": "workmate-offline", "version": "1"}
HELLO = {"protocolVersion": VERSION, "capabilities": {"tools": {}}, "serverInfo": INFO}
ARGS = {"name": NAME, "arguments": {"service": "intranet"}}
INIT = {"protocolVersion": VERSION, "capabilities": {}, "clientInfo": INFO}
RPC = "2.0"


class ToolError(Exception):
    """Only bounded categories cross the process boundary."""


def require(ok: bool, reason: str = "protocol") -> None:
    if not ok:
        raise ToolError(reason)


def encode(value: object) -> bytes:
    data = (
        json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        + b"\n"
    )
    require(len(data) <= LIMIT, "too_large")
    return data


def unique(items: list) -> dict:
    obj = dict(items)
    require(len(obj) == len(items))
    return obj


def decode(data: bytes) -> dict:
    require(len(data) <= LIMIT, "too_large")
    require(data.endswith(b"\n") and data.count(b"\n") == 1)
    obj = json.loads(data.decode(), object_pairs_hook=unique, parse_constant=reject)
    require(type(obj) is dict)
    return obj


def reject(_: str) -> None:
    raise ToolError("protocol")


def project(snapshot: dict) -> dict:
    from workmate import business

    result = business.service(snapshot or None, "intranet")
    return {k: result[k] for k in ("status", "observed_at", "expires_at", "reason")}


def request(method: str, params: dict, seq: int | None = None) -> dict:
    obj = {"jsonrpc": RPC, "method": method, "params": params}
    if seq is not None:
        obj["id"] = seq
    return obj


def valid(data: dict, method: str) -> bool:
    if (
        set(data) - {"jsonrpc", "method", "params", "id"}
        or data.get("jsonrpc") != RPC
        or data.get("method") != method
    ):
        return False
    params = data.get("params", {})
    if method == "notifications/initialized":
        return "id" not in data and params == {}
    if method == "initialize":
        if (
            type(params) is not dict
            or set(params) != set(INIT)
            or params["protocolVersion"] != VERSION
            or params["capabilities"] != {}
        ):
            return False
        info = params["clientInfo"]
        return (
            type(info) is dict
            and {"name", "version"} <= set(info) <= {"name", "version", "title"}
            and all(
                type(v) is str and 0 < len(v) <= 128 and v.strip() and v.isprintable()
                for v in info.values()
            )
        )
    return params == ({} if method == "tools/list" else ARGS)


def serve() -> None:
    # The inherited pipe holds one synthetic snapshot, never a database handle.
    with os.fdopen(int(sys.argv[1]), "rb") as pipe:
        snapshot = decode(pipe.read(LIMIT + 1))
    seen = set()
    for method in ("initialize", "notifications/initialized", "tools/list", "tools/call"):
        data = decode(sys.stdin.buffer.readline(LIMIT + 1))
        seq = data.get("id")
        valid_id = (type(seq) is int and abs(seq) < 2**53) or (
            type(seq) is str and 0 < len(seq) <= 128 and seq.isprintable()
        )
        if not valid(data, method) or (
            method != "notifications/initialized" and (not valid_id or seq in seen)
        ):
            if "id" in data:
                sys.stdout.buffer.write(
                    encode(
                        {
                            "jsonrpc": RPC,
                            "id": seq if valid_id else None,
                            "error": {"code": -32602, "message": "Rejected"},
                        }
                    )
                )
                sys.stdout.buffer.flush()
            return
        if method == "notifications/initialized":
            continue
        seen.add(seq)
        if method == "initialize":
            result = HELLO
        elif method == "tools/list":
            result = {"tools": [TOOL]}
        else:
            result = {
                "content": [{"type": "text", "text": json.dumps(project(snapshot))}],
                "isError": False,
            }
        sys.stdout.buffer.write(encode({"jsonrpc": RPC, "id": seq, "result": result}))
        sys.stdout.buffer.flush()


def start(fd: int) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-I", "-B", str(Path(__file__).resolve()), str(fd)],
        pass_fds=(fd,),
        env={},
        cwd="/",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )


def exchange(proc: subprocess.Popen, deadline: float) -> dict:
    def read() -> bytes:
        left = deadline - time.monotonic()
        require(left > 0 and bool(select.select([proc.stdout], [], [], left)[0]), "timeout")
        return os.read(proc.stdout.fileno(), LIMIT + 1)

    def call(seq: int, method: str, params: dict) -> dict:
        proc.stdin.write(encode(request(method, params, seq)))
        data = b""
        while b"\n" not in data:
            chunk = read()
            require(bool(chunk), "disconnected")
            data += chunk
            require(len(data) <= LIMIT, "too_large")
        reply = decode(data)
        require(reply.get("jsonrpc") == RPC and type(reply.get("id")) is int and reply["id"] == seq)
        require("error" not in reply, "remote_error")
        require(set(reply) == {"jsonrpc", "id", "result"} and type(reply["result"]) is dict)
        return reply["result"]

    require(call(1, "initialize", INIT) == HELLO, "handshake")
    proc.stdin.write(encode(request("notifications/initialized", {})))
    require(call(2, "tools/list", {}) == {"tools": [TOOL]}, "untrusted_tool")
    out = call(3, "tools/call", ARGS)
    require(set(out) == {"content", "isError"} and out["isError"] is False)
    content = out["content"]
    require(type(content) is list and len(content) == 1)
    text = content[0]
    require(
        type(text) is dict
        and set(text) == {"text", "type"}
        and text["type"] == "text"
        and isinstance(text["text"], str)
    )
    proc.stdin.close()
    require(read() == b"")
    require(proc.wait(timeout=max(0, deadline - time.monotonic())) == 0, "disconnected")
    return decode(text["text"].encode() + b"\n")


def query(snapshot: dict | None, *, source: str = "native") -> dict:
    require(source in ("native", "mcp"), "source")
    require(not snapshot or snapshot.get("service", "intranet") == "intranet")
    if source == "native":
        return project(snapshot or {})
    # Only the fact that a notice exists affects this tool. Never pass its text.
    data = {}
    if snapshot:
        require(snapshot.get("status") in ("healthy", "outage", "unknown"))
        observed = snapshot.get("observed_at")
        require(type(observed) is str and len(observed) <= 64)
        if not set(observed) <= set("0123456789TZ+-:."):
            observed = "invalid"
        notice = snapshot.get("notice")
        data = {
            "observed_at": observed,
            "status": snapshot["status"],
            "notice": "1" if isinstance(notice, str) and notice.strip() else "",
        }
    deadline = time.monotonic() + TIMEOUT
    try:
        raw = encode(data)
        rd, wr = os.pipe()
        with os.fdopen(rd, "rb"), os.fdopen(wr, "wb", buffering=0) as writer:
            writer.write(raw)
            writer.close()
            proc = start(rd)
        try:
            output = exchange(proc, deadline)
            require(output == project(data), "invalid_result")
            return output
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdin.close()
            proc.stdout.close()
    except subprocess.TimeoutExpired:
        raise ToolError("timeout") from None
    except OSError, ValueError, RecursionError:
        raise ToolError("transport") from None


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    serve()
