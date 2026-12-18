"""Synthetic existing tickets. No creation operation or model write capability."""

from alembic import op

revision = "010"
down_revision = "009"

GRANTS = [("it_north", "north"), ("it_south", "south")]
SEED = [
    (
        "IT-DEMO-17",
        "lin",
        "north",
        "内网连接不稳定",
        "会议室内网连接间歇中断",
        "network",
        "normal",
        "open",
        1,
        "2026-12-14T08:30:00+00:00",
        "seed",
    ),
    (
        "IT-DEMO-18",
        "lin",
        "north",
        "显示器偶尔闪屏",
        "外接屏幕偶尔出现闪烁",
        "hardware",
        "normal",
        "open",
        1,
        "2026-12-15T02:40:00+00:00",
        "seed",
    ),
    (
        "IT-DEMO-27",
        "chen",
        "south",
        "打印队列暂停",
        "南区打印任务停留在队列",
        "office",
        "normal",
        "open",
        1,
        "2026-12-15T03:10:00+00:00",
        "seed",
    ),
]
EVENTS = [
    ("seed-" + t[0], t[0], 1, t[1], "employee", None, "open", "导入虚构存量工单", t[9], "seed")
    for t in SEED
]


def upgrade() -> None:
    db = op.get_bind()
    op.execute("""CREATE TABLE ticket_grant(
        employee_id TEXT NOT NULL REFERENCES it_staff(employee_id) ON DELETE CASCADE,
        scope TEXT NOT NULL CHECK(scope IN ('north','south')), PRIMARY KEY(employee_id,scope))""")
    op.execute("""CREATE TABLE ticket(
        number TEXT NOT NULL PRIMARY KEY, requester_id TEXT NOT NULL REFERENCES employee(id),
        scope TEXT NOT NULL CHECK(scope IN ('north','south')),title TEXT NOT NULL,
        summary TEXT NOT NULL, category TEXT NOT NULL,priority TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('open','in_progress','waiting_user','resolved','closed','cancelled')),
        version INTEGER NOT NULL CHECK(version>0),updated_at TEXT NOT NULL,
        origin TEXT NOT NULL CHECK(origin='seed'))""")
    op.execute("""CREATE TABLE ticket_event(
        id TEXT NOT NULL PRIMARY KEY,number TEXT NOT NULL REFERENCES ticket(number),
        seq INTEGER NOT NULL CHECK(seq>0),actor_id TEXT NOT NULL REFERENCES employee(id),
        role TEXT NOT NULL CHECK(role IN ('it','employee')),from_status TEXT,to_status TEXT NOT NULL,
        note TEXT NOT NULL,created_at TEXT NOT NULL,origin TEXT NOT NULL CHECK(origin IN ('seed','manual')),
        UNIQUE(number,seq))""")
    op.execute("""CREATE TABLE ticket_call(
        run_id TEXT PRIMARY KEY NOT NULL REFERENCES agent_run(id),
        tool_name TEXT NOT NULL CHECK(tool_name IN ('list_my_tickets','get_ticket')),
        owner_id TEXT NOT NULL REFERENCES employee(id), observed_at TEXT NOT NULL,
        observation TEXT NOT NULL)""")
    # Bootstrap only still-active synthetic officers in their original demo scope.
    # Thereafter the ticket grant is independent. Re-adding staff does not recreate it.
    db.exec_driver_sql(
        """INSERT INTO ticket_grant
        SELECT i.employee_id,d.scope FROM it_staff i JOIN employee e ON e.id=i.employee_id
        JOIN document_grant d ON d.employee_id=i.employee_id
        WHERE i.employee_id=? AND d.scope=? AND e.active=1""",
        GRANTS,
    )
    db.exec_driver_sql("INSERT INTO ticket VALUES(?,?,?,?,?,?,?,?,?,?,?)", SEED)
    db.exec_driver_sql("INSERT INTO ticket_event VALUES(?,?,?,?,?,?,?,?,?,?)", EVENTS)
    for action in ("UPDATE", "DELETE"):
        op.execute(f"""CREATE TRIGGER ticket_event_no_{action} BEFORE {action} ON ticket_event
            BEGIN SELECT RAISE(ABORT,'append only'); END""")
    op.execute("""CREATE TRIGGER ticket_next BEFORE INSERT ON ticket_event WHEN
      NEW.origin!='manual' OR NOT EXISTS(SELECT 1 FROM ticket WHERE number=NEW.number
      AND version=NEW.seq-1 AND status=NEW.from_status)
      BEGIN SELECT RAISE(ABORT,'stale event'); END""")
    op.execute("""CREATE TRIGGER ticket_audited BEFORE UPDATE OF version,status,updated_at ON ticket
        WHEN NEW.version!=OLD.version+1 OR NOT EXISTS(SELECT 1 FROM ticket_event
          WHERE number=OLD.number AND seq=NEW.version AND from_status=OLD.status
          AND to_status=NEW.status AND created_at=NEW.updated_at)
        BEGIN SELECT RAISE(ABORT,'event required'); END""")
    for table in ("ticket", "ticket_grant"):
        for action in ("INSERT", "UPDATE", "DELETE"):
            op.execute(f"""CREATE TRIGGER tick_{table}_{action} AFTER {action} ON {table}
            BEGIN UPDATE visibility_clock SET tick=tick+1 WHERE id=1; END""")


def downgrade() -> None:
    db = op.get_bind()
    if (
        db.exec_driver_sql("SELECT * FROM ticket ORDER BY number").all() != SEED
        or db.exec_driver_sql("SELECT * FROM ticket_grant ORDER BY employee_id").all() != GRANTS
        or db.exec_driver_sql("SELECT * FROM ticket_event ORDER BY number,seq").all() != EVENTS
        or db.exec_driver_sql("SELECT 1 FROM ticket_call LIMIT 1").first()
        or db.exec_driver_sql(
            "SELECT 1 FROM idempotency_record WHERE operation='ticket_transition' LIMIT 1"
        ).first()
        or db.exec_driver_sql(
            "SELECT 1 FROM agent_run WHERE model_alias='mock-ticket-v1' LIMIT 1"
        ).first()
    ):
        raise RuntimeError("Restore matching backup before removing ticket history")
    for table in ("ticket_call", "ticket_event", "ticket", "ticket_grant"):
        op.drop_table(table)
