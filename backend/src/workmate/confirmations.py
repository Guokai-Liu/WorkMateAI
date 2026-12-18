"""Human-only actions. All mutation functions run inside the caller's BEGIN IMMEDIATE."""

import json
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

from sqlalchemy import Connection

from . import agent_loop as loop
from . import agent_tools as tools
from . import business, devices, tickets
from .provider import Failure
from .store import Problem, check_run_limit, digest, emit, record, replay, row, sql, stamp, uid

MODEL = "human-card-v1"
TICKET = "create_ticket"
APPLY = "create_application"
MAX_AGE = 600
PHASE = {
    "pending": "waiting_confirmation",
    "committed": "completed",
    "cancelled": "cancelled",
    "expired": "failed",
    "stale": "failed",
}
RULE = "north-notebook-36-v1"
SKU = "NB-N-14"


def check(condition: object, code: str = "STALE_CARD", status: int = 409) -> None:
    if not condition:
        raise Problem(status, code)


def insert(db: Connection, query: str, *args) -> None:
    check(sql(db, query, *args).rowcount == 1, "STORAGE", 503)


def save(db: Connection, scope: tuple, body: dict, fp: str, resource: str) -> None:
    record(db, scope, fp, resource)
    check(replay(db, scope, body)[1] == resource, "STORAGE", 503)


def audit(db: Connection, card_id: str, op: str, actor: str, data: dict) -> None:
    insert(
        db,
        "INSERT INTO action_audit VALUES(?,?,?,?,?,?)",
        uid(),
        card_id,
        op,
        actor,
        loop.encode(data),
        stamp(),
    )


def get(db: Connection, actor: str, card_id: str) -> dict:
    devices.employee(db, actor)
    return business.one(
        db,
        """SELECT f.* FROM confirmation f JOIN agent_run r ON r.id=f.run_id
         JOIN conversation c ON c.id=r.conversation_id AND c.owner_id=f.actor_id
         WHERE f.actor_id=? AND f.id=? AND r.model_alias=?""",
        actor,
        card_id,
        MODEL,
    )


def envelope(c: Mapping) -> dict:
    return {
        k: c[k]
        for k in (
            "id",
            "actor_id",
            "run_id",
            "source_run_id",
            "action",
            "schema_version",
            "expires_at",
        )
    }


def unpack(c: Mapping) -> dict:
    raw = c["canonical_payload"]
    check(digest(raw) == c["payload_hash"], "CARD_INTEGRITY")
    data = json.loads(raw)
    check(raw == loop.encode({**envelope(c), "payload": data["payload"]}), "CARD_INTEGRITY")
    return data["payload"]


def stock(db: Connection, scope: str) -> dict:
    item = business.one(
        db,
        "SELECT sku,model,version,on_hand>reserved AS available FROM inventory WHERE sku=? AND scope=?",
        SKU,
        scope,
    )
    check(item["available"], "OUT_OF_STOCK")
    return item


def eligible(db: Connection, owner: str, asset: str, exclude: str | None = None) -> dict:
    devices.employee(db, owner)
    d = next((d for d in devices.list_my_devices(db, owner) if d["asset_no"] == asset), None)
    check(d)
    event = row(db, "SELECT * FROM device_event WHERE asset_no=? ORDER BY seq DESC LIMIT 1", asset)
    check(
        event
        and event["kind"] == "issued"
        and event["holder_id"] == owner
        and event["occurred_on"] == d["issued_on"]
    )
    result = tools.replacement(db, owner, asset, exclude)
    check(result["reason_codes"] == ["needs_reason"], "INELIGIBLE")
    proof = tools.policy(db, owner, "device")
    check(proof["valid"] and proof["ref"] == result["policy_ref"])
    rule = row(
        db, "SELECT * FROM policy_rule WHERE policy_version_id=? AND enabled=1", proof["ref"]
    )
    check(
        rule
        and rule["rule_version"] == RULE
        and rule["min_months"] == 36
        and rule["clause_ref"] == "第二条"
        and rule["allowed_sku"] == SKU,
        "RULE_CHANGED",
    )
    scope = business.profile(db, {"user_ref": owner})["scope"]
    return {
        "device_id": asset,
        "device_model": d["model"],
        "issued_on": d["issued_on"],
        "scope": scope,
        "rule_version": RULE,
        "policy_version_id": proof["ref"],
        "generation": proof["generation"],
        "clause": "第二条",
        "months": 36,
        "due": result["due"],
        "quantity": 1,
        "sku": SKU,
    }


def source(db: Connection, owner: str, rid: str) -> Mapping:
    t = loop.turn(db, rid)
    check(t and t["owner_id"] == owner, "NOT_FOUND", 404)
    check(t["phase"] == "completed" and t["status"] == "completed")
    return t


def proposal(t: Mapping, facts: dict) -> str | None:
    state = json.loads(t["context"])
    if (
        t["outcome"] == "feedback"
        and state.get("feedback") == "unresolved"
        and facts.get(tools.POLICY, {}).get("valid")
    ):
        return TICKET
    if t["outcome"] == "check" and facts.get(tools.CHECK, {}).get("reason_codes") == [
        "needs_reason"
    ]:
        return APPLY
    return None


def performance_issue(reason: str) -> bool:
    # Explicit symptoms only. Reject plain denials even if another keyword occurs.
    text = re.sub(r"\s+", "", reason)
    symptom = r"(?:卡顿|缓慢|死机|性能(?:不足|问题|下降|差|瓶颈|低下|不够|不佳)|内存不足|运行慢|反应慢|过热|蓝屏|频繁崩溃|速度慢)"
    denial = r"(?:没[有]?|不存在|并非|没有出现|未[曾见]?|无|不再|从不|不)(?:任何|出现|明显|实际|发生|遇到|存在|什么|过|的){0,3}"
    if re.search(denial + symptom, text) or re.search(
        r"性能(?:很|完全|一直|依然|非常)?(?:良好|正常|充足|够用|好|没有问题|没问题|无问题|无异常)|(?:卡顿|性能问题|故障)(?:已|并)?(?:不存在|消失|解决|没有)",
        text,
    ):
        return False
    return bool(re.search(symptom, text))


def build(db: Connection, owner: str, t: Mapping, action: str, reason: str) -> dict:
    try:
        loop.verified(db, t)
        facts = loop.restore(db, t)
    except Failure, KeyError, ValueError, TypeError:
        raise Problem(409, "STALE_CARD") from None
    check(proposal(t, facts) == action, "INVALID_PROPOSAL")
    state = json.loads(t["context"])
    asset = state.get("asset") or facts[tools.DEVICE][0]["asset_no"]
    if action == TICKET:
        check(not reason, "INVALID_INPUT", 422)
        d = next(i for i in facts[tools.DEVICE] if i["asset_no"] == asset)
        proof = facts[tools.POLICY]
        return {
            "title": "内网访问异常",
            "device_id": asset,
            "device_model": d["model"],
            "issued_on": d["issued_on"],
            "scope": business.profile(db, {"user_ref": owner})["scope"],
            "category": "network",
            "priority": "normal",
            "description": f"仅本人内网{state['symptom']}，设备 {asset}。已提示核对网线或办公 Wi-Fi，反馈仍未解决。",
            "service_observed": facts[tools.SERVICE]["observed_at"],
            "guide_version": proof["ref"],
            "generation": proof["generation"],
            "next_status": "open",
        }
    check(
        4 <= len(reason) <= 500 and performance_issue(reason),
        "PERFORMANCE_REQUIRED",
        422,
    )
    data = eligible(db, owner, asset)
    item = stock(db, data["scope"])
    return dict(
        data,
        model=item["model"],
        inventory_version=item["version"],
        reason=reason,
        next_status="pending",
    )


def verify(db: Connection, c: Mapping) -> dict:
    payload = unpack(c)
    owner = c["actor_id"]
    t = source(db, owner, c["source_run_id"])
    current = build(db, owner, t, c["action"], payload.get("reason", ""))
    check(loop.encode(current) == loop.encode(payload))
    return payload


def receipt(c: Mapping) -> dict:
    result = None
    if c["status"] == "committed":
        ticket = c["action"] == TICKET
        result = {
            "type": "ticket" if ticket else "application",
            "number": c["result_ref"],
            "status": "open" if ticket else "pending",
        }
    return {
        **envelope(c),
        "status": c["status"],
        "result_ref": result,
        "payload_hash": c["payload_hash"],
    }


def emit_card(db: Connection, rid: str, kind: str, **payload: str | None) -> None:
    emit(db, rid, kind, **payload)
    # RAISE(IGNORE) can advance the cursor without inserting the event. Require
    # the matching row in this transaction. NoResultFound rolls back both HTTP
    # commands (503) and the periodic expiry sweep (retry on the next tick).
    sql(
        db,
        """SELECT 1 FROM agent_run r JOIN run_event e ON e.run_id=r.id AND e.seq=r.last_seq
           WHERE r.id=? AND r.last_seq=? AND e.kind=? AND e.payload=?""",
        rid,
        1 if kind == "confirmation.required" else 2,
        kind,
        json.dumps(payload, ensure_ascii=False),
    ).one()


def close(db: Connection, c: dict, status: str, number: str | None = None) -> None:
    insert(
        db,
        "UPDATE confirmation SET status=?,result_ref=? WHERE id=? AND status='pending'",
        status,
        number,
        c["id"],
    )
    c.update(status=status, result_ref=number)
    audit(db, c["id"], "decision", c["actor_id"], receipt(c))
    emit_card(
        db,
        c["run_id"],
        "run." + PHASE[status],
        error=status if status in ("stale", "expired") else None,
    )


def expired(c: Mapping) -> bool:
    return business.now() >= datetime.fromisoformat(c["expires_at"])


def refresh(db: Connection, c: dict) -> None:
    if c["status"] != "pending":
        return
    if expired(c):
        close(db, c, "expired")
        return
    try:
        verify(db, c)
    except Problem as e:
        if e.status >= 500:
            raise
        close(db, c, "stale")
    else:
        if expired(c):
            close(db, c, "expired")


def view(db: Connection, c: dict) -> dict:
    refresh(db, c)
    data = receipt(c)
    if c["status"] == "pending":
        data.update(payload=unpack(c), canonical_payload=c["canonical_payload"])
    return data


def sweep(db: Connection) -> None:
    if row(db, "SELECT 1 FROM sqlite_master WHERE name='confirmation'"):
        for c in (
            sql(
                db,
                "SELECT * FROM confirmation WHERE status='pending' AND expires_at<=?",
                business.now().isoformat(timespec="microseconds"),
            )
            .mappings()
            .all()
        ):
            if expired(c):
                close(db, dict(c), "expired")


def propose(
    db: Connection,
    owner: str,
    rid: str,
    body: dict,
    key: str,
    session: str,
    *,
    trace_ref: str | None = None,
) -> dict:
    from .telemetry import bind

    devices.employee(db, owner)
    t = source(db, owner, rid)
    scope = (owner, "propose", rid, key)
    fp, hit = replay(db, scope, body)
    if hit:
        result = view(db, get(db, owner, hit))
        if trace_ref:
            bind(db, trace_ref, result["run_id"], "confirmation")
        return result
    check(t["config_id"] == digest(f"{rid}:{session}"), "SESSION_CHANGED", 403)
    check(not row(db, "SELECT 1 FROM confirmation WHERE source_run_id=?", rid), "ALREADY_PROPOSED")
    cid = t["conversation_id"]
    check(
        not row(
            db,
            "SELECT 1 FROM agent_run WHERE conversation_id=? AND status IN ('queued','running')",
            cid,
        ),
        "BUSY",
    )
    check_run_limit(db, owner)
    action = body["action"]
    payload = build(db, owner, t, action, body.get("reason", ""))
    mid, out, run, card_id = uid(), uid(), uid(), uid()
    now = stamp()
    ordinal = sql(
        db, "SELECT max(ordinal)+1 FROM message WHERE conversation_id=?", cid
    ).scalar_one()
    insert(
        db,
        "INSERT INTO message VALUES(?,?,?,'user',?,?,?)",
        mid,
        cid,
        ordinal,
        "核对报障内容" if action == TICKET else "核对换机申请",
        uid(),
        now,
    )
    insert(
        db,
        "INSERT INTO message VALUES(?,?,?,'assistant',?,NULL,?)",
        out,
        cid,
        ordinal + 1,
        "请查看确认记录。",
        now,
    )
    insert(
        db,
        """INSERT INTO agent_run(id,conversation_id,input_message_id,output_message_id,status,provider_mode,provider_name,model_alias,config_id,created_at,ended_at)
                 VALUES(?,?,?,?,'completed','mock',?,?,?,?,?)""",
        run,
        cid,
        mid,
        out,
        devices.PROVIDER,
        MODEL,
        digest(f"{run}:{session}"),
        time.time(),
        time.time(),
    )
    deadline = (
        (business.now() + timedelta(seconds=MAX_AGE))
        .astimezone(UTC)
        .isoformat(timespec="microseconds")
    )
    raw = loop.encode(
        {
            "id": card_id,
            "actor_id": owner,
            "run_id": run,
            "source_run_id": rid,
            "action": action,
            "schema_version": 1,
            "expires_at": deadline,
            "payload": payload,
        }
    )
    insert(
        db,
        "INSERT INTO confirmation VALUES(?,?,?,?,?,?,?,1,?,'pending',NULL)",
        card_id,
        owner,
        run,
        rid,
        action,
        raw,
        digest(raw),
        deadline,
    )
    audit(db, card_id, "propose", owner, {"hash": digest(raw), "source": rid})
    emit_card(db, run, "confirmation.required", confirmation_id=card_id)
    insert(db, "UPDATE conversation SET updated_at=? WHERE id=?", now, cid)
    save(db, scope, body, fp, card_id)
    if trace_ref:
        bind(db, trace_ref, run, "confirmation", created=True)
    return view(db, get(db, owner, card_id))


def number(db: Connection, ticket: bool) -> str:
    if ticket:
        n = sql(
            db, "SELECT coalesce(max(CAST(substr(number,9) AS INTEGER)),0)+1 FROM ticket"
        ).scalar_one()
        check(n <= 99999999, "NUMBER_LIMIT")
        return f"IT-DEMO-{n}"
    n = sql(
        db,
        "SELECT coalesce(max(CAST(substr(number,6) AS INTEGER)),0)+1 FROM application WHERE scope='north'",
    ).scalar_one()
    check(n <= 99, "NUMBER_LIMIT")
    return f"AP-N-{n:02d}"


def create_business(db: Connection, c: dict, p: dict, num: str) -> None:
    owner = c["actor_id"]
    now = stamp()
    if c["action"] == TICKET:
        insert(
            db,
            "INSERT INTO ticket VALUES(?,?,?,?,?,?,?,'open',1,?,'confirmed',?)",
            num,
            owner,
            p["scope"],
            p["title"],
            p["description"],
            p["category"],
            p["priority"],
            now,
            c["id"],
        )
        insert(
            db,
            "INSERT INTO ticket_event VALUES(?,?,1,?,'employee',NULL,'open',?,?,'manual')",
            uid(),
            num,
            owner,
            "本人确认创建工单",
            now,
        )
        check(
            tickets.find(db, {"role": "employee", "user_ref": owner}, num)["confirmation_id"]
            == c["id"]
        )
    else:
        insert(
            db,
            "INSERT INTO application VALUES(?,?,?,?,?,?,?,?,'pending',1,?,?,'confirmed',?)",
            num,
            owner,
            p["device_id"],
            p["sku"],
            p["scope"],
            p["reason"],
            p["rule_version"],
            p["policy_version_id"],
            now,
            now,
            c["id"],
        )
        check(
            business.application(db, {"role": "employee", "user_ref": owner}, num)["status"]
            == "pending"
        )


def decide(db: Connection, owner: str, card_id: str, body: dict, key: str) -> dict | Problem:
    c = get(db, owner, card_id)
    scope = (owner, "decision", card_id, key)
    fp, hit = replay(db, scope, body)
    check(body["payload_hash"] == c["payload_hash"], "HASH_MISMATCH")
    unpack(c)
    refresh(db, c)
    if c["status"] == "expired":
        return Problem(410, "EXPIRED")
    if c["status"] == "stale":
        return Problem(409, "STALE_CARD")
    desired = "committed" if body["decision"] == "confirm" else "cancelled"
    if c["status"] == "pending":
        p = unpack(c)
        num = number(db, c["action"] == TICKET) if desired == "committed" else None
        check(not expired(c), "EXPIRED", 410)
        close(db, c, desired, num)
        if num:
            create_business(db, c, p, num)
    check(c["status"] == desired, "DECISION_CONFLICT")
    if not hit:
        save(db, scope, body, fp, card_id)
    check(get(db, owner, card_id) == c, "STORAGE", 503)
    return receipt(c)


def review_target(db: Connection, user: dict, num: str) -> dict:
    check(user["role"] == "it", "FORBIDDEN", 403)
    # Historical rows have no confirmation or authority to reserve stock.
    target = business.one(
        db, "SELECT * FROM application WHERE number=? AND origin='confirmed'", num
    )
    check(target["employee_id"] != user["user_ref"] and user["role"] == "it", "FORBIDDEN", 403)
    business.application(db, user, num)
    return target


def approve(db: Connection, user: dict, num: str, body: dict, key: str) -> dict:
    target = review_target(db, user, num)
    reviewer = user["user_ref"]
    owner = target["employee_id"]
    scope = (reviewer, "approval", num, key)
    fp, hit = replay(db, scope, body)
    card_id = target["confirmation_id"]
    if hit:
        saved = business.one(
            db,
            "SELECT receipt FROM action_audit WHERE confirmation_id=? AND operation='approval' AND actor=? AND id=?",
            card_id,
            reviewer,
            hit,
        )
        return json.loads(saved["receipt"])
    check(target["status"] == "pending" and target["version"] == body["version"], "STALE_VERSION")
    card = business.one(
        db,
        "SELECT * FROM confirmation WHERE id=? AND actor_id=? AND result_ref=? AND status='committed' AND action=?",
        card_id,
        owner,
        num,
        APPLY,
    )
    p = unpack(card)
    check(
        all(
            p[k] == target[k]
            for k in ("device_id", "scope", "sku", "reason", "rule_version", "policy_version_id")
        )
    )
    approve_it = body["decision"] == "approve"
    if not approve_it:
        check(body["reason"], "NOTE_REQUIRED", 422)
    state = "approved" if approve_it else "rejected"
    if approve_it:
        current = eligible(db, owner, p["device_id"], num)
        check(all(p[k] == v for k, v in current.items()), "RULE_CHANGED")
        item = stock(db, p["scope"])
        check(item["model"] == p["model"])
        check(
            sql(
                db,
                """UPDATE inventory SET reserved=reserved+1,version=version+1 WHERE sku=? AND scope=? AND version=? AND reserved<on_hand""",
                SKU,
                p["scope"],
                item["version"],
            ).rowcount
            == 1,
            "OUT_OF_STOCK",
        )
    now = stamp()
    insert(
        db,
        "UPDATE application SET status=?,updated_at=?,version=version+1 WHERE number=? AND status='pending' AND version=?",
        state,
        now,
        num,
        target["version"],
    )
    insert(
        db,
        "INSERT INTO approval VALUES(?,?,?,?,?,?,'confirmed')",
        num,
        owner,
        reviewer,
        state,
        body["reason"],
        now,
    )
    result = {
        "number": num,
        "status": state,
        "version": target["version"] + 1,
        "approval_id": uid(),
        "reserved_delta": int(approve_it),
    }
    audit(db, card_id, "approval", reviewer, result)
    audit_id = business.one(
        db, "SELECT id FROM action_audit WHERE confirmation_id=? AND operation='approval'", card_id
    )["id"]
    save(db, scope, body, fp, audit_id)
    check(review_target(db, user, num)["status"] == state, "STORAGE", 503)
    if approve_it:
        check(eligible(db, owner, p["device_id"], num) == current)
    return result


def project(db: Connection, owner: str, item: dict) -> None:
    c = business.one(
        db, "SELECT * FROM confirmation WHERE actor_id=? AND run_id=?", owner, item["run_id"]
    )
    phase = "expired" if c["status"] == "pending" and expired(c) else c["status"]
    item.update(status=PHASE[phase], partial_text="", confirmation_id=c["id"])
    if item["role"] == "assistant":
        item["text"] = "本人确认记录"


def snapshot(db: Connection, data: dict) -> None:
    card = business.one(db, "SELECT * FROM confirmation WHERE run_id=?", data["id"])
    phase = "expired" if card["status"] == "pending" and expired(card) else card["status"]
    data.update(
        status=PHASE[phase], confirmation_id=card["id"], source_run_id=card["source_run_id"]
    )
    if phase != "committed":
        data.update(output_message_id=None, error=None if phase == "pending" else phase)
