"""Closed question grammar and projections for the local read-only ticket tools."""

import json
import re

from sqlalchemy import Connection

from . import devices, tickets
from .store import Problem, row

MODEL = "mock-ticket-v1"
STALE = "工单记录或权限已变化，请重新查询我的工单。"
PREFIX = r"(?:请问|请)?(?:帮我)?(?:查询|查看|列出|查一下|看看|查)?\s*"
FILTER = {
    "待接单": "open",
    "处理中": "in_progress",
    "待补充": "waiting_user",
    "已解决": "resolved",
    "待确认解决": "resolved",
    "已关闭": "closed",
    "已撤销": "cancelled",
}


def intent(question: str) -> dict | None:
    match = re.fullmatch(
        PREFIX
        + r"(?:我名下|我的|本人名下|我)(?:的|有)?(?:哪些|什么|多少)?("
        + "|".join(FILTER)
        + r")?的?工单(?:有哪些|列表|清单|进度|状态)?[？?。]?",
        question,
    )
    if match:
        status = match[1]
        return {
            "kind": "tool_call",
            "name": "list_my_tickets",
            "arguments": {"status": FILTER[status]} if status else {},
        }
    match = re.fullmatch(
        PREFIX
        + r"(?:我的)?(?:工单(?:号|编号)?)?\s*(IT-DEMO-[0-9]{1,8})\s*(?:现在|目前)?(?:的)?(?:是什么状态|状态|进度|进展|处理进度|怎么样了|到哪了|处理到哪了|处理到哪一步了|处理状态|详情)?(?:怎么样|如何)?[？?。]?",
        question,
        re.ASCII | re.IGNORECASE,
    )
    if match:
        return {
            "kind": "tool_call",
            "name": "get_ticket",
            "arguments": {"number": match[1].upper()},
        }
    return None


def observe(db: Connection, owner: str, call: dict) -> str:
    devices.employee(db, owner)
    user = {"role": "employee", "user_ref": owner}
    args = call["arguments"]
    if call["name"] == "get_ticket":
        ticket = tickets.find(db, user, args["number"])
        items = [{key: ticket[key] for key in tickets.COLUMNS.split(",")}]
    elif call["name"] == "list_my_tickets":
        page = tickets.listing(db, user, **args)
        if page["next_cursor"]:
            raise Problem(409, "TOO_MANY")
        items = page["items"]
    else:
        raise Problem(403, "UNKNOWN_TOOL")
    # No user-entered descriptions, event notes, names or raw timestamps in model text.
    if any(
        not re.fullmatch(r"IT-DEMO-[0-9]{1,8}", t["number"])
        or not re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9 -]{1,64}", t["title"])
        or type(t["version"]) is not int
        for t in items
    ):
        raise Problem(409, "INVALID_TICKET")
    for item in items:
        del item["updated_at"]
    return json.dumps({"items": items}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def render(data: dict) -> str:
    items = data["items"]
    if not items:
        return "你目前没有符合条件的工单。"
    lines = [
        f"- **{t['number']}** · {t['title']} · {tickets.LABELS[t['status']]}（版本 {t['version']}）"
        for t in items
    ]
    return "你的工单查询结果\n\n" + "\n".join(lines)


def project(db: Connection, owner: str, item: dict) -> None:
    item["partial_text"] = ""
    if item["role"] != "assistant":
        return
    saved = row(
        db,
        """SELECT d.*,m.text AS question FROM ticket_call d
       JOIN agent_run r ON r.id=d.run_id JOIN message m ON m.id=r.input_message_id
       WHERE d.run_id=? AND d.owner_id=? AND r.output_message_id=? AND r.status='completed'
       AND m.conversation_id=r.conversation_id AND m.role='user'""",
        item["run_id"],
        owner,
        item["id"],
    )
    call = intent(saved["question"]) if saved else None
    if call and saved["tool_name"] == call["name"]:
        try:
            current = observe(db, owner, call)
        except Problem:
            current = None
        if current == saved["observation"]:
            data = json.loads(current)
            if item["text"] == render(data):
                item["tool"] = {
                    "name": call["name"],
                    "count": len(data["items"]),
                    "observed_at": saved["observed_at"],
                }
                return
    item["text"] = STALE
