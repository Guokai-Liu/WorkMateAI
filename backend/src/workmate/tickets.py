"""Scoped reads shared by employees and their Agent. Only the human API calls transition."""

from typing import Literal

from sqlalchemy import Connection

from .store import Problem, record, replay, row, sql, stamp, uid

Status = Literal["open", "in_progress", "waiting_user", "resolved", "closed", "cancelled"]
LABELS = {
    "open": "待接单",
    "in_progress": "处理中",
    "waiting_user": "待补充",
    "resolved": "待确认解决",
    "closed": "已关闭",
    "cancelled": "已撤销",
}
# (target, human action, requires explanation)
EDGES = {
    ("it", "open"): [("in_progress", "接单", False)],
    ("it", "in_progress"): [
        ("in_progress", "更新进度", True),
        ("waiting_user", "请求补充", True),
        ("resolved", "提交解决方案", True),
    ],
    ("employee", "open"): [("cancelled", "撤销工单", True)],
    ("employee", "waiting_user"): [("in_progress", "补充材料", True)],
    ("employee", "resolved"): [("in_progress", "反馈未解决", True), ("closed", "确认解决", False)],
}
COLUMNS = "number,title,status,version,updated_at"
ACL = """((?='employee' AND requester_id=?) OR (?='it' AND EXISTS(
    SELECT 1 FROM ticket_grant g WHERE g.employee_id=? AND g.scope=ticket.scope)))"""


def scope(user: dict) -> tuple:
    return (user["role"], user["user_ref"]) * 2


def find(db: Connection, user: dict, number: str) -> dict:
    ticket = row(db, f"SELECT * FROM ticket WHERE number=? AND {ACL}", number, *scope(user))
    if not ticket:
        raise Problem(404, "NOT_FOUND")
    return dict(ticket)


def listing(
    db: Connection,
    user: dict,
    status: Status | None = None,
    cursor: str | None = None,
    limit: int = 50,
) -> dict:
    if cursor is not None:
        find(db, user, cursor)
    items = [
        dict(item)
        for item in sql(
            db,
            f"""SELECT {COLUMNS} FROM ticket
        WHERE {ACL} AND (? IS NULL OR status=?) AND number>? ORDER BY number LIMIT ?""",
            *scope(user),
            status,
            status,
            cursor or "",
            limit + 1,
        ).mappings()
    ]
    return {
        "items": items[:limit],
        "next_cursor": items[limit - 1]["number"] if len(items) > limit else None,
    }


def detail(db: Connection, user: dict, number: str) -> dict:
    ticket = find(db, user, number)
    ticket.pop("confirmation_id", None)
    ticket["events"] = [
        dict(event)
        for event in sql(
            db, "SELECT * FROM ticket_event WHERE number=? ORDER BY seq", number
        ).mappings()
    ]
    ticket["actions"] = [
        {"to": to, "label": label, "required": required}
        for to, label, required in EDGES.get((user["role"], ticket["status"]), ())
    ]
    return ticket


def transition(db: Connection, user: dict, number: str, body: dict, key: str) -> dict:
    ticket = find(db, user, number)
    owner, role = user["user_ref"], user["role"]
    identity = (owner, "ticket_transition", number, key)
    fingerprint, hit = replay(db, identity, body)
    version, target, note = body["version"], body["to"], body["note"]
    if not hit:
        if ticket["version"] != version:
            raise Problem(409, "STALE_VERSION")
        old = ticket["status"]
        options = {to: required for to, _, required in EDGES.get((role, old), ())}
        if target not in options:
            raise Problem(409, "ILLEGAL_TRANSITION")
        if options[target] and not note:
            raise Problem(422, "NOTE_REQUIRED")
        hit, now = uid(), stamp()
        if (
            sql(
                db,
                "INSERT INTO ticket_event VALUES(?,?,?,?,?,?,?,?,?,'manual')",
                hit,
                number,
                version + 1,
                owner,
                role,
                old,
                target,
                note,
                now,
            ).rowcount
            != 1
        ):
            raise Problem(503, "STORAGE")
        if (
            sql(
                db,
                f"""UPDATE ticket SET status=?,version=version+1,updated_at=?
            WHERE number=? AND status=? AND version=? AND {ACL}""",
                target,
                now,
                number,
                old,
                version,
                *scope(user),
            ).rowcount
            != 1
        ):
            raise Problem(409, "STALE_VERSION")
        record(db, identity, fingerprint, hit)
        current = find(db, user, number)
        if (
            current["version"] != version + 1
            or current["status"] != target
            or replay(db, identity, body)[1] != hit
        ):
            raise Problem(503, "STORAGE")
    # A replay returns the original receipt, never today's potentially newer state.
    receipt = row(
        db,
        """SELECT number,to_status AS status,seq AS version,id AS event_id
       FROM ticket_event WHERE id=? AND number=? AND actor_id=? AND role=? AND origin='manual'
       AND seq=? AND to_status=? AND note=?""",
        hit,
        number,
        owner,
        role,
        version + 1,
        target,
        note,
    )
    if not receipt:
        raise Problem(503, "STORAGE")
    return dict(receipt)
