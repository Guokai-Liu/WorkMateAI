"""Offline read models. No model, tool dispatcher or state-changing path."""

import re
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import Connection

from .store import Problem, row, sql

DeviceState = Literal["active", "returned"]
RequestState = Literal["pending", "approved", "rejected"]
Service = Literal["intranet", "vpn", "mail", "printing"]
TTL = 900
# Scope always comes from the object and the current authenticated user.
PERSONAL = """((?='employee' AND p.employee_id=?) OR
    (?='it' AND EXISTS(SELECT 1 FROM business_grant g
     WHERE g.employee_id=? AND g.scope=p.scope)))"""
DEVICE = f"""SELECT d.asset_no AS id,d.asset_no,d.model AS alias,d.category,d.issued_on,d.status,p.scope
    FROM device d JOIN employee_profile p ON p.employee_id=d.holder_id
    WHERE {PERSONAL}"""
STOCK = """SELECT i.sku,i.model,i.scope,i.on_hand,i.reserved,i.on_hand-i.reserved AS available,i.version
    FROM inventory i JOIN business_grant g ON g.scope=i.scope WHERE g.employee_id=?"""
REQUEST_FROM = f""" FROM application a JOIN employee_profile p ON p.employee_id=a.employee_id AND p.scope=a.scope
    JOIN device d ON d.asset_no=a.device_id AND d.holder_id=a.employee_id
    JOIN inventory i ON i.sku=a.sku AND i.scope=a.scope
    WHERE {PERSONAL}"""


REQUEST = "SELECT a.number,a.sku,a.status,a.version,a.updated_at,a.scope" + REQUEST_FROM
REQUEST_PAGE = (
    """SELECT a.number,a.sku,a.status,a.version,a.updated_at,a.scope,
    coalesce((SELECT decision FROM approval WHERE application_id=a.number),'pending') AS result_status"""
    + REQUEST_FROM
)


def identity(user: dict) -> tuple:
    return (user["role"], user["user_ref"]) * 2


def one(db: Connection, query: str, *args) -> dict:
    found = row(db, query, *args)
    if not found:
        raise Problem(404, "NOT_FOUND")
    return dict(found)


def profile(db: Connection, user: dict) -> dict:
    return one(
        db,
        """SELECT e.name,p.department,p.position,p.scope FROM employee_profile p
       JOIN employee e ON p.employee_id=e.id WHERE e.id=? AND e.active=1""",
        user["user_ref"],
    )


def page(db: Connection, query: str, args: tuple, key: str, cursor: str | None, limit: int) -> dict:
    # Identifiers are module constants. Cursors must still be in the filtered scope.
    if cursor is not None:
        one(db, f"SELECT 1 FROM ({query}) WHERE {key}=?", *args, cursor)
    items = [
        dict(r)
        for r in sql(
            db,
            f"SELECT * FROM ({query}) WHERE {key}>? ORDER BY {key} LIMIT ?",
            *args,
            cursor or "",
            limit + 1,
        ).mappings()
    ]
    return {
        "items": items[:limit],
        "next_cursor": items[limit - 1][key] if len(items) > limit else None,
    }


def devices(
    db: Connection, user: dict, status: DeviceState | None, cursor: str | None, limit: int
) -> dict:
    return page(
        db,
        DEVICE + " AND (? IS NULL OR d.status=?)",
        (*identity(user), status, status),
        "asset_no",
        cursor,
        limit,
    )


def device(db: Connection, user: dict, asset: str) -> dict:
    result = one(db, DEVICE + " AND d.asset_no=?", *identity(user), asset)
    # Never project a prior holder's timeline. Reject inconsistent imported snapshots.
    events = [
        dict(r)
        for r in sql(
            db,
            """SELECT e.kind,e.occurred_on,e.origin FROM device_event e
       JOIN device d ON d.asset_no=e.asset_no AND d.holder_id=e.holder_id
       WHERE e.asset_no=? AND e.seq>coalesce((SELECT max(seq) FROM device_event
       WHERE asset_no=? AND holder_id<>d.holder_id),0) ORDER BY seq""",
            asset,
            asset,
        ).mappings()
    ]
    if not events and row(
        db, "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stock_issue'"
    ):
        delivery = row(
            db,
            """SELECT 'issued' AS kind,s.issued_on AS occurred_on,'onboarding' AS origin
            FROM stock_issue s JOIN device d ON d.asset_no=s.asset AND d.holder_id=s.owner
            JOIN onboard_receipt r ON r.id=s.receipt AND r.actor=s.owner
            WHERE s.asset=? AND r.decision='confirm' AND r.node='pickup'""",
            asset,
        )
        if delivery:
            events.append(dict(delivery))
    if (
        not events
        or events[0]["occurred_on"] != result["issued_on"]
        or (events[-1]["kind"] == "returned") != (result["status"] == "returned")
    ):
        raise Problem(409, "BUSINESS_CHANGED")
    return dict(result, events=events)


def inventory(db: Connection, user: dict, sku: str | None, cursor: str | None, limit: int) -> dict:
    if user["role"] != "it":
        raise Problem(403, "IT_ONLY")
    return page(
        db,
        STOCK + " AND (? IS NULL OR i.sku=?)",
        (user["user_ref"], sku, sku),
        "sku",
        cursor,
        limit,
    )


def applications(
    db: Connection, user: dict, status: RequestState | None, cursor: str | None, limit: int
) -> dict:
    # Resolve integrity in the same scoped query without disclosing decision details.
    result = page(
        db,
        REQUEST_PAGE + " AND (? IS NULL OR a.status=?)",
        (*identity(user), status, status),
        "number",
        cursor,
        limit,
    )
    for item in result["items"]:
        if item.pop("result_status") != item["status"]:
            raise Problem(409, "BUSINESS_CHANGED")
    return result


def application(db: Connection, user: dict, number: str) -> dict:
    result = one(db, REQUEST + " AND a.number=?", *identity(user), number)
    result.update(
        one(
            db,
            """SELECT device_id,reason,rule_version,policy_version_id,created_at,origin
        FROM application WHERE number=?""",
            number,
        )
    )
    decision = row(
        db, """SELECT decision,reason,decided_at FROM approval WHERE application_id=?""", number
    )
    if (decision["decision"] if decision else "pending") != result["status"]:
        raise Problem(409, "BUSINESS_CHANGED")
    return dict(result, decision=dict(decision) if decision else None)


def now() -> datetime:
    return datetime.now(UTC)


def service(data: dict | None, name: Service) -> dict:
    """Evaluate age after the WAL/session checks so crossing the deadline fails closed."""
    current = now()
    result = {
        "service": name,
        "status": "unknown",
        "notice": None,
        "observed_at": None,
        "checked_at": current.isoformat(),
        "expires_at": None,
        "reason": "missing",
    }
    if not data:
        return result
    try:
        if not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,6})?(?:Z|[+]00:00)",
            data["observed_at"],
        ):
            return dict(result, reason="invalid")
        observed = datetime.fromisoformat(data["observed_at"])
        expires = observed + timedelta(seconds=TTL)
    except ValueError, TypeError, OverflowError:
        return dict(result, reason="invalid")
    result["observed_at"] = observed.isoformat()
    if observed > current:
        return dict(result, reason="future")
    if current >= expires:
        return dict(result, reason="expired")
    if (
        data["status"] not in ("healthy", "outage")
        or not isinstance(data["notice"], str)
        or not data["notice"].strip()
    ):
        return dict(result, reason="unconfirmed")
    return dict(
        result,
        status=data["status"],
        notice=data["notice"],
        expires_at=expires.isoformat(),
        reason=None,
    )
