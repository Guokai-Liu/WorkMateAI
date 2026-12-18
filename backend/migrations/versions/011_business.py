"""Read-only fixtures. Preserve the owners, permissions and receipts already in 010."""

import hashlib
import json
from datetime import UTC, datetime, timedelta

from alembic import op
from sqlalchemy import Connection

revision = "011"
down_revision = "010"
TABLES = (
    "employee_profile",
    "business_grant",
    "device_event",
    "inventory",
    "service_snapshot",
    "application",
    "approval",
)
PROFILES = [
    ("lin", "north", "运营部", "运营专员"),
    ("chen", "south", "设计部", "视觉设计师"),
    ("it_north", "north", "信息部", "北区经办"),
    ("it_south", "south", "信息部", "南区经办"),
    ("zhou", "north", "财务部", "会计助理"),
]
STOCK = [
    ("NB-N-14", "north", "云杉 14", 6, 2),
    ("NB-N-16", "north", "云杉 16", 1, 1),
    ("NB-S-14", "south", "青松 14", 0, 0),
    ("NB-S-16", "south", "青松 16", 3, 1),
]
REQUESTS = [
    (
        "AP-N-01",
        "lin",
        "D-1001",
        "NB-N-14",
        "north",
        "编译时频繁卡顿",
        "approved",
        "2026-12-11",
        "it_north",
        "性能复测已完成",
    ),
    (
        "AP-N-02",
        "lin",
        "D-1001",
        "NB-N-16",
        "north",
        "大型表格打开慢",
        "rejected",
        "2026-11-10",
        "it_north",
        "此前材料缺少复测记录",
    ),
    (
        "AP-S-01",
        "chen",
        "D-2001",
        "NB-S-16",
        "south",
        "图像处理较慢",
        "pending",
        "2026-12-12",
        None,
        None,
    ),
]


def fingerprint(db: Connection) -> str:
    digest = hashlib.sha256()
    for name in TABLES:
        rows = db.exec_driver_sql(f"SELECT * FROM {name} ORDER BY 1,2").all()
        digest.update(json.dumps([name, [list(r) for r in rows]], allow_nan=False).encode())
    return digest.hexdigest()


def upgrade() -> None:
    db = op.get_bind()
    op.execute("""CREATE TABLE employee_profile(
       employee_id TEXT PRIMARY KEY NOT NULL REFERENCES employee(id),
       scope TEXT NOT NULL CHECK(scope IN ('north','south')),department TEXT NOT NULL,position TEXT NOT NULL)""")
    db.exec_driver_sql(
        """INSERT INTO employee_profile SELECT id,?,?,? FROM employee WHERE id=?""",
        [(s, d, p, e) for e, s, d, p in PROFILES],
    )
    op.execute("""CREATE TRIGGER profile_new_zhou AFTER INSERT ON employee WHEN NEW.id='zhou'
       BEGIN INSERT INTO employee_profile VALUES('zhou','north','财务部','会计助理'); END""")
    op.execute("""CREATE TABLE business_grant(
       employee_id TEXT NOT NULL,scope TEXT NOT NULL,PRIMARY KEY(employee_id,scope),
       FOREIGN KEY(employee_id,scope) REFERENCES ticket_grant(employee_id,scope) ON DELETE CASCADE)""")
    op.execute("""INSERT INTO business_grant SELECT g.employee_id,g.scope FROM ticket_grant g
       JOIN employee_profile p ON p.employee_id=g.employee_id AND p.scope=g.scope
       JOIN employee e ON e.id=p.employee_id AND e.active=1 WHERE e.id IN ('it_north','it_south')""")
    op.execute("""CREATE TRIGGER revoke_business_scope BEFORE UPDATE OF employee_id,scope ON ticket_grant
       WHEN NEW.employee_id!=OLD.employee_id OR NEW.scope!=OLD.scope
       BEGIN DELETE FROM business_grant WHERE employee_id=OLD.employee_id AND scope=OLD.scope; END""")
    op.execute("""CREATE TABLE device_event(
       asset_no TEXT NOT NULL REFERENCES device(asset_no),seq INTEGER NOT NULL CHECK(seq>0),
       holder_id TEXT NOT NULL REFERENCES employee(id),kind TEXT NOT NULL CHECK(kind IN
       ('issued','transferred','returned')),occurred_on TEXT,origin TEXT NOT NULL DEFAULT 'seed'
       CHECK(origin='seed'),PRIMARY KEY(asset_no,seq))""")
    # Never invent a transfer or return date for an altered 010 device.
    for asset, owner, issued, status in db.exec_driver_sql(
        "SELECT asset_no,holder_id,issued_on,status FROM device"
    ):
        history = [(owner, "issued", issued)]
        if (asset, owner, issued) == ("D-1002", "lin", "2024-06-20"):
            history = [("chen", "issued", "2023-09-01"), (owner, "transferred", issued)]
        if status == "returned":
            known = (asset, owner, issued) == ("D-1003", "lin", "2022-04-01")
            history.append((owner, "returned", "2025-03-07" if known else None))
        db.exec_driver_sql(
            "INSERT INTO device_event(asset_no,seq,holder_id,kind,occurred_on) VALUES(?,?,?,?,?)",
            [(asset, i, *event) for i, event in enumerate(history, 1)],
        )
    op.execute("""CREATE TABLE inventory(
       sku TEXT PRIMARY KEY NOT NULL, scope TEXT NOT NULL CHECK(scope IN ('north','south')),
       model TEXT NOT NULL,on_hand INTEGER NOT NULL,reserved INTEGER NOT NULL,
       version INTEGER NOT NULL DEFAULT 1 CHECK(typeof(version)='integer' AND version>=1),
       CHECK(typeof(on_hand)='integer' AND typeof(reserved)='integer'
         AND on_hand BETWEEN 0 AND 9007199254740991 AND reserved BETWEEN 0 AND on_hand),
       UNIQUE(sku,scope))""")
    db.exec_driver_sql(
        "INSERT INTO inventory(sku,scope,model,on_hand,reserved) VALUES(?,?,?,?,?)", STOCK
    )
    op.execute("""CREATE TABLE service_snapshot(service TEXT PRIMARY KEY NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('healthy','outage','unknown')),
        observed_at TEXT NOT NULL,notice TEXT NOT NULL)""")
    now = datetime.now(UTC).replace(microsecond=0)
    db.exec_driver_sql(
        "INSERT INTO service_snapshot VALUES(?,?,?,?)",
        [
            ("intranet", "outage", now.isoformat(), "内网接入异常，信息部正在处理。"),
            ("vpn", "healthy", now.isoformat(), "远程接入服务正常。"),
            ("mail", "healthy", (now - timedelta(hours=1)).isoformat(), "邮件服务正常。"),
        ],
    )
    op.execute("""CREATE TABLE application(
        number TEXT PRIMARY KEY NOT NULL, employee_id TEXT NOT NULL REFERENCES employee(id),
        device_id TEXT NOT NULL REFERENCES device(asset_no),sku TEXT NOT NULL,scope TEXT NOT NULL,
        reason TEXT NOT NULL,rule_version TEXT NOT NULL,policy_version_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')),
        version INTEGER NOT NULL CHECK(version>0),created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
        origin TEXT NOT NULL CHECK(origin='seed'),FOREIGN KEY(sku,scope) REFERENCES inventory(sku,scope),
        UNIQUE(number,employee_id,status))""")
    op.execute("""CREATE TABLE approval(
        application_id TEXT PRIMARY KEY NOT NULL,applicant_id TEXT NOT NULL,
        reviewer_id TEXT NOT NULL REFERENCES employee(id) CHECK(reviewer_id!=applicant_id),
        decision TEXT NOT NULL CHECK(decision IN ('approved','rejected')),reason TEXT NOT NULL,
        decided_at TEXT NOT NULL,origin TEXT NOT NULL CHECK(origin='seed'),
        FOREIGN KEY(application_id,applicant_id,decision) REFERENCES application(number,employee_id,status))""")
    for no, owner, asset, sku, scope, reason, status, day, reviewer, reply in REQUESTS:
        if not db.exec_driver_sql(
            """SELECT 1 FROM device WHERE asset_no=? AND holder_id=? AND status='active'
              AND category='笔记本' AND issued_on<=?""",
            (asset, owner, day),
        ).first():
            continue
        if (
            reviewer
            and not db.exec_driver_sql("SELECT 1 FROM employee WHERE id=?", (reviewer,)).first()
        ):
            continue
        start = day + "T01:00:00+00:00"
        end = day + "T03:00:00+00:00" if reviewer else start
        db.exec_driver_sql(
            """INSERT INTO application VALUES(?,?,?,?,?,?,'seed-rule-1','seed-policy-1',?,?,?,?,'seed')""",
            (no, owner, asset, sku, scope, reason, status, 2 if reviewer else 1, start, end),
        )
        if reviewer:
            db.exec_driver_sql(
                "INSERT INTO approval VALUES(?,?,?,?,?,?,'seed')",
                (no, owner, reviewer, status, reply, end),
            )
    for name in TABLES:
        for verb in ("INSERT", "UPDATE", "DELETE"):
            op.execute(f"""CREATE TRIGGER clock_{name}_{verb} AFTER {verb} ON {name}
                 BEGIN UPDATE visibility_clock SET tick=tick+1 WHERE id=1; END""")
    op.execute("CREATE TABLE business_baseline(digest TEXT NOT NULL PRIMARY KEY)")
    db.exec_driver_sql("INSERT INTO business_baseline VALUES(?)", (fingerprint(db),))


def downgrade() -> None:
    db = op.get_bind()
    if db.exec_driver_sql("SELECT digest FROM business_baseline").scalars().all() != [
        fingerprint(db)
    ]:
        raise RuntimeError("Restore matching backup before removing changed business data")
    op.execute("DROP TRIGGER profile_new_zhou")
    op.execute("DROP TRIGGER revoke_business_scope")
    op.drop_table("business_baseline")
    for name in reversed(TABLES):
        op.drop_table(name)
