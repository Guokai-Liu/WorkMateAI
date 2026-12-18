"""Employee read model. Neither caller-supplied IDs nor model text reach the SQL scope."""

import json
import re
import time

from sqlalchemy import Connection

from .store import Problem, row, sql

PROVIDER = "DeviceAgent"
TOOL = "list_my_devices"
STALE = "设备归属或记录已变化，请重新查询我的设备。"


def employee(db: Connection, owner: str) -> None:
    if not row(
        db,
        """SELECT 1 FROM employee e WHERE e.id=? AND e.active=1 AND
        NOT EXISTS(SELECT 1 FROM it_staff WHERE employee_id=e.id)""",
        owner,
    ):
        raise Problem(403, "DEVICE_ACCESS")


def list_my_devices(db: Connection, owner: str) -> list[dict]:
    employee(db, owner)
    rows = (
        sql(
            db,
            """SELECT asset_no,category,model,issued_on FROM device
        WHERE holder_id=? AND status='active' ORDER BY asset_no LIMIT 51""",
            owner,
        )
        .mappings()
        .all()
    )
    if len(rows) > 50 or any(
        not re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9 -]{1,32}", r["model"]) for r in rows
    ):
        raise Problem(409, "DEVICE_INVALID")
    return [dict(item) for item in rows]


def observation(devices: list[dict]) -> str:
    return json.dumps(devices, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def render(items: list[dict]) -> str:
    if not items:
        return "你名下目前没有在用设备。"
    lines = [
        f"- **{d['category']} · {d['model']}**（{d['asset_no']}），{d['issued_on']} 领用"
        for d in items
    ]
    return f"你名下有 {len(items)} 台在用设备。\n\n" + "\n".join(lines)


def project(db: Connection, owner: str, item: dict) -> None:
    item["partial_text"] = ""
    if item["role"] != "assistant":
        return
    saved = row(
        db,
        """SELECT d.observation,d.observed_at FROM device_call d JOIN agent_run r ON r.id=d.run_id
        WHERE d.run_id=? AND d.owner_id=? AND r.output_message_id=? AND r.status='completed'""",
        item["run_id"],
        owner,
        item["id"],
    )
    try:
        current = list_my_devices(db, owner)
    except Problem:
        current = None
    if (
        current is None
        or not saved
        or saved["observation"] != observation(current)
        or item["text"] != render(current)
    ):
        item["text"] = STALE
    else:
        item["tool"] = {"name": TOOL, "count": len(current), "observed_at": saved["observed_at"]}


def valid_session(db: Connection, owner: str, binding: str, rid: str) -> bool:
    from .store import digest

    return any(
        digest(f"{rid}:{h}") == binding
        for h in sql(
            db,
            "SELECT token_hash FROM session WHERE employee_id=? AND expires>?",
            owner,
            time.time(),
        ).scalars()
    )
