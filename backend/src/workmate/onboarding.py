"""Single synthetic operations cohort. Receipts are durable completion checkpoints."""

import json
import time
from datetime import UTC, datetime, timedelta
from graphlib import CycleError, TopologicalSorter

from sqlalchemy import Connection

from .store import Problem, digest, row, sql, uid

RULES = {
    "prepare": set(),
    "eligibility": set(),
    "pickup": {"prepare"},
    "license": {"pickup", "eligibility"},
}
LABELS = {
    "prepare": "核对备货",
    "pickup": "本人领取",
    "eligibility": "核对软件资格",
    "license": "模拟软件授权",
}
SOFTWARE = "运营报表 · 标准版"
ASSET = "D-9001"
APPLICATION = "AP-N-01"


def require(ok: object) -> None:
    if not ok:
        raise Problem(409, "BUSINESS_CHANGED")


def write(db: Connection, q: str, *args) -> None:
    if sql(db, q, *args).rowcount != 1:
        raise Problem(503, "PERSISTENCE_FAILED")


def subject(db: Connection, u: dict) -> dict:
    person = row(
        db,
        """SELECT e.name,p.* FROM employee_profile p JOIN employee e ON e.id=p.employee_id
        WHERE e.active=1 AND e.id='lin' AND p.scope='north' AND p.department='运营部'
        AND p.position='运营专员' AND NOT EXISTS(SELECT 1 FROM it_staff WHERE employee_id=e.id)""",
    )
    if person and (
        u["role"] == "employee"
        and u["user_ref"] == person["employee_id"]
        or u["role"] == "it"
        and row(
            db,
            """SELECT 1 FROM business_grant g JOIN employee_profile p
        ON p.employee_id=g.employee_id AND p.scope=g.scope WHERE g.employee_id=? AND g.scope=?""",
            u["user_ref"],
            person["scope"],
        )
    ):
        return dict(person)
    return {}


def graph(db: Connection) -> tuple:
    nodes = {n["node"]: dict(n) for n in sql(db, "SELECT * FROM onboard_node").mappings()}
    edges = {k: set() for k in nodes}
    for node, dep in sql(db, "SELECT * FROM onboard_edge"):
        require(node in nodes and dep in nodes)
        edges[node].add(dep)
    try:
        order = tuple(TopologicalSorter(edges).static_order())
    except CycleError as e:
        raise Problem(409, "BUSINESS_CHANGED") from e
    require(edges == RULES)
    done = {
        n["node"]: dict(n)
        for n in sql(
            db, "SELECT id,node,completed_at FROM onboard_receipt WHERE decision='confirm'"
        ).mappings()
    }
    for kind, table in (("pickup", "stock_issue"), ("license", "software_grant")):
        expected = [done[kind]["id"]] if kind in done else []
        require(sql(db, f"SELECT receipt FROM {table}").scalars().all() == expected)
    for node, n in nodes.items():
        require(n["owner"] == "lin" and n["version"] == 1 + int(node in done))
        if node in done:
            require(edges[node] <= done.keys())
    return order, done


def facts(db: Connection, node: str, done: dict) -> dict | None:
    if node == "eligibility":
        return {"软件": SOFTWARE}
    if node == "license":
        binding = row(
            db,
            """SELECT 1 FROM stock_issue s JOIN device d ON s.asset=d.asset_no
            AND s.owner=d.holder_id WHERE s.application_id=? AND s.receipt=? AND d.status='active'
            AND d.category='笔记本' AND d.asset_no=? AND s.owner='lin' AND s.sku='NB-N-14' AND d.issued_on=s.issued_on""",
            APPLICATION,
            done["pickup"]["id"],
            ASSET,
        )
        if not binding or row(db, "SELECT 1 FROM software_grant WHERE asset=?", ASSET):
            return None
        return {"绑定设备": ASSET, "软件": SOFTWARE}
    stock = row(
        db,
        """SELECT i.*,a.version AS revision,r.decided_at,r.reviewer_id FROM application a
        JOIN approval r ON a.number=r.application_id AND r.applicant_id=a.employee_id
        JOIN inventory i ON i.sku=a.sku AND a.scope=i.scope
        JOIN device original ON original.asset_no=a.device_id AND original.holder_id=a.employee_id
        WHERE a.number=? AND a.device_id='D-1001' AND a.origin='seed' AND r.origin='seed' AND a.employee_id='lin'
        AND a.scope='north' AND a.status='approved' AND r.decision='approved'
        AND i.sku='NB-N-14' AND i.reserved>0 AND i.on_hand>=i.reserved
        AND NOT EXISTS (SELECT 1 FROM stock_issue WHERE application_id=a.number)
        AND NOT EXISTS (SELECT 1 FROM device WHERE asset_no=?)""",
        APPLICATION,
        ASSET,
    )
    if not stock:
        return None
    return {
        "已批准": APPLICATION,
        "批准时间": stock["decided_at"],
        "审批人": stock["reviewer_id"],
        "申请版本": stock["revision"],
        "设备": ASSET,
        "型号": stock["model"],
        "SKU": stock["sku"],
        "库存版本": stock["version"],
        "库存变动": "在库和预留各减 1" if node == "pickup" else "不扣减",
    }


def role(node: str) -> str:
    return "it" if node == "prepare" else "employee"


def board(db: Connection, u: dict) -> dict:
    person = subject(db, u)
    if not person:
        return {"person": None, "items": []}
    order, done = graph(db)
    items = []
    for n in order:
        waiting = sorted(RULES[n] - done.keys())
        state = (
            "done"
            if n in done
            else "waiting"
            if waiting
            else "ready"
            if facts(db, n, done)
            else "blocked"
        )
        items.append(
            {
                "node": n,
                "title": LABELS[n],
                "role": role(n),
                "status": state,
                "requires": [LABELS[x] for x in waiting],
                "version": 2 if n in done else 1,
                "receipt": done.get(n),
                "can_review": state == "ready" and role(n) == u["role"],
            }
        )
    return {"person": person, "items": items}


def authorize(db: Connection, u: dict, node: str) -> dict:
    p = subject(db, u)
    if not p or node not in RULES or role(node) != u["role"]:
        raise Problem(404, "NOT_FOUND")
    return p


def snapshot(db: Connection, p: dict, u: dict, node: str, version: int, expires: int) -> str:
    _, done = graph(db)
    require(version == 1 and node not in done and RULES[node] <= done.keys())
    evidence = facts(db, node, done)
    require(evidence)
    obj = {
        "节点": LABELS[node],
        "节点版本": version,
        "员工": p["name"],
        "工号": p["employee_id"],
        "岗位": p["department"] + " · " + p["position"],
        "区域": p["scope"],
        "操作人": u["name"],
        "操作账号": u["user_ref"],
        "到期时间": expires,
        "前置回执": [done[n]["id"] for n in sorted(RULES[node])],
        **evidence,
    }
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def review(db: Connection, u: dict, node: str, version: int, key: str) -> dict:
    p = authorize(db, u, node)
    actor = u["user_ref"]
    old = row(
        db,
        "SELECT * FROM onboard_review WHERE actor=? AND node=? AND request_key=?",
        actor,
        node,
        key,
    )
    expires = old["expires"] if old else int(time.time()) + 600
    payload = snapshot(db, p, u, node, version, expires)
    if old:
        rid = old["id"]
        require(
            old["payload"] == payload
            and not row(db, "SELECT 1 FROM onboard_receipt WHERE review_id=?", rid)
        )
        require(time.time() < expires)
    else:
        rid = uid()
        write(
            db,
            "INSERT INTO onboard_review VALUES(?,?,?,?,?,?,?)",
            rid,
            node,
            actor,
            key,
            version,
            payload,
            expires,
        )
    return {
        "review_id": rid,
        "payload": payload,
        "payload_hash": digest(payload),
        "expires_at": expires,
    }


def pickup(db: Connection, rid: str, on: str) -> None:
    i = row(db, "SELECT * FROM inventory WHERE sku='NB-N-14'")
    write(
        db,
        """UPDATE inventory SET reserved=reserved-1,on_hand=on_hand-1,version=version+1
        WHERE sku=? AND version=? AND reserved>0 AND on_hand>=reserved""",
        i["sku"],
        i["version"],
    )
    write(db, "INSERT INTO device VALUES(?,'lin','笔记本',?,?,'active')", ASSET, i["model"], on)
    write(
        db,
        "INSERT INTO stock_issue VALUES(?,?,?,'lin',?,?,?,?,-1)",
        APPLICATION,
        rid,
        i["sku"],
        ASSET,
        on,
        i["on_hand"],
        i["reserved"],
    )
    require(
        row(
            db,
            "SELECT 1 FROM inventory WHERE sku=? AND on_hand=? AND reserved=? AND version=?",
            i["sku"],
            i["on_hand"] - 1,
            i["reserved"] - 1,
            i["version"] + 1,
        )
    )


def decide(db: Connection, u: dict, node: str, body: dict, key: str) -> dict:
    p = authorize(db, u, node)
    actor = u["user_ref"]
    rid = body["review_id"]
    review = row(
        db, "SELECT * FROM onboard_review WHERE id=? AND node=? AND actor=?", rid, node, actor
    )
    if not review:
        raise Problem(404, "NOT_FOUND")
    require(review["payload"] and digest(review["payload"]) == body["payload_hash"])
    action = "confirm" if body["confirmed"] else "cancel"
    old = row(
        db,
        "SELECT * FROM onboard_receipt WHERE actor=? AND node=? AND request_key=?",
        actor,
        node,
        key,
    )
    if old:
        require(old["review_id"] == rid and old["decision"] == action)
        return dict(old)
    require(not row(db, "SELECT 1 FROM onboard_receipt WHERE review_id=?", rid))
    expires = review["expires"]
    if time.time() >= expires:
        raise Problem(410, "EXPIRED")
    if body["confirmed"]:
        _, prior = graph(db)
        require(review["payload"] == snapshot(db, p, u, node, review["version"], expires))
    now = datetime.fromtimestamp(time.time(), UTC)
    receipt = uid()
    write(
        db,
        "INSERT INTO onboard_receipt VALUES(?,?,?,?,?,?,?)",
        receipt,
        rid,
        node,
        actor,
        key,
        action,
        now.isoformat(),
    )
    if body["confirmed"]:
        # A receipt insertion must not alter the reviewed inputs.
        captured = json.loads(review["payload"])
        observed = facts(db, node, prior)
        require(observed and observed.items() <= captured.items())
        if node == "pickup":
            pickup(db, receipt, (now + timedelta(hours=8)).date().isoformat())
        if node == "license":
            write(db, "INSERT INTO software_grant VALUES(?,'lin',?,?)", receipt, ASSET, SOFTWARE)
        write(db, "UPDATE onboard_node SET version=2 WHERE node=? AND version=1", node)
        _, done = graph(db)
        require(done[node]["id"] == receipt)
        if node == "pickup":
            require(facts(db, "license", done))
        elif node == "license":
            require(
                row(
                    db,
                    """SELECT 1 FROM software_grant g JOIN device d ON g.asset=d.asset_no
                AND g.owner=d.holder_id WHERE g.owner='lin' AND g.receipt=? AND g.asset=? AND
                g.software=? AND d.status='active'""",
                    receipt,
                    ASSET,
                    SOFTWARE,
                )
            )
    require(subject(db, u) == p and time.time() < expires)
    return dict(row(db, "SELECT * FROM onboard_receipt WHERE id=?", receipt))
