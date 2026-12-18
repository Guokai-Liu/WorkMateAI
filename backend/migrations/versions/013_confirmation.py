"""Rebuild the two parent/child pairs with FKs on throughout the migration."""

from alembic import op

revision = "013"
down_revision = "012"
TABLES = ("ticket", "ticket_event", "application", "approval")
OLD = "CHECK(origin='seed')"
NEW = "CHECK(origin IN ('seed','confirmed'))"
LINK = ", confirmation_id TEXT UNIQUE REFERENCES confirmation(id) CHECK((origin='seed')=(confirmation_id IS NULL))"
BEFORE = "NEW.origin!='manual' OR NOT EXISTS"
AFTER = """NOT (NEW.origin='manual' AND NEW.seq=1 AND NEW.from_status IS NULL AND
    EXISTS(SELECT 1 FROM ticket WHERE number=NEW.number AND origin='confirmed'
      AND version=1 AND status=NEW.to_status AND requester_id=NEW.actor_id AND updated_at=NEW.created_at))
    AND (NEW.origin!='manual' OR NOT EXISTS"""


def rebuild(up: bool) -> None:
    db = op.get_bind()
    commands = []
    original = {
        name: db.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).scalar_one()
        for name in TABLES
    }
    triggers = {
        name: db.exec_driver_sql(
            "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name=?", (name,)
        ).all()
        for name in TABLES
    }
    # Copy data before reinstalling audit triggers: do not emit historical events twice.
    for name in TABLES:
        ddl = original[name]
        for trigger, body in triggers[name]:
            if trigger == "ticket_next":
                if up:
                    body = body.replace(BEFORE, AFTER).replace(
                        "status=NEW.from_status)", "status=NEW.from_status))"
                    )
                else:
                    body = body.replace(AFTER, BEFORE).replace(
                        "status=NEW.from_status))", "status=NEW.from_status)"
                    )
            commands.append(body)
        if name != "ticket_event":
            ddl = ddl.replace(OLD, NEW) if up else ddl.replace(NEW, OLD)
        if name in ("application", "ticket"):
            ddl = ddl.replace(NEW, NEW + LINK) if up else ddl.replace(LINK, "")
        db.exec_driver_sql(f"ALTER TABLE {name} RENAME TO prior_{name}")
        db.exec_driver_sql(ddl)
        columns = ",".join(
            x[1] for x in db.exec_driver_sql(f"PRAGMA table_info({'prior_' if up else ''}{name})")
        )
        db.exec_driver_sql(f"INSERT INTO {name}({columns}) SELECT {columns} FROM prior_{name}")
    for name in reversed(TABLES):
        db.exec_driver_sql(f"DROP TABLE prior_{name}")
    for body in commands:
        db.exec_driver_sql(body)
    if db.exec_driver_sql("PRAGMA foreign_key_check").first():
        raise RuntimeError("foreign key mismatch")


def upgrade() -> None:
    op.execute("""CREATE TABLE policy_rule(
        rule_version TEXT PRIMARY KEY NOT NULL,policy_version_id TEXT UNIQUE NOT NULL REFERENCES document_version(id),
        clause_ref TEXT NOT NULL,min_months INTEGER NOT NULL,allowed_sku TEXT NOT NULL REFERENCES inventory(sku),
        enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)))""")
    op.execute("""CREATE TABLE confirmation(
        id TEXT PRIMARY KEY NOT NULL,actor_id TEXT NOT NULL REFERENCES employee(id),
        run_id TEXT NOT NULL UNIQUE REFERENCES agent_run(id),
        source_run_id TEXT NOT NULL UNIQUE REFERENCES assistant_turn(run_id),
        action TEXT NOT NULL CHECK(action IN ('create_ticket','create_application')),
        canonical_payload TEXT NOT NULL,payload_hash TEXT NOT NULL,
        schema_version INTEGER NOT NULL CHECK(schema_version=1),expires_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','stale','expired','cancelled','committed')),
        result_ref TEXT UNIQUE,CHECK((status='committed')=(result_ref IS NOT NULL)))""")
    op.execute("""CREATE TABLE action_audit(
        id TEXT PRIMARY KEY NOT NULL,confirmation_id TEXT NOT NULL REFERENCES confirmation(id),
        operation TEXT NOT NULL CHECK(operation IN ('propose','decision','approval')),
        actor TEXT NOT NULL REFERENCES employee(id),receipt TEXT NOT NULL,created_at TEXT NOT NULL,
        UNIQUE(confirmation_id,operation))""")
    rebuild(True)
    op.execute(
        """CREATE UNIQUE INDEX active_replacement ON application(device_id) WHERE status IN ('pending','approved')"""
    )
    op.execute("""CREATE TRIGGER immutable_card BEFORE UPDATE ON confirmation
        WHEN OLD.status!='pending' OR NEW.status='pending' OR OLD.id!=NEW.id OR OLD.actor_id!=NEW.actor_id
         OR OLD.action!=NEW.action OR OLD.source_run_id!=NEW.source_run_id OR OLD.run_id!=NEW.run_id
         OR OLD.payload_hash!=NEW.payload_hash OR OLD.canonical_payload!=NEW.canonical_payload
         OR OLD.expires_at!=NEW.expires_at OR OLD.schema_version!=NEW.schema_version
        BEGIN SELECT RAISE(ABORT,'immutable snapshot'); END""")
    for name in ("confirmation", "action_audit", "policy_rule"):
        for verb in ("UPDATE", "DELETE"):
            if name == "confirmation" and verb == "UPDATE":
                continue
            if name == "policy_rule" and verb == "UPDATE":
                continue
            op.execute(f"""CREATE TRIGGER protect_{name}_{verb} BEFORE {verb} ON {name}
              BEGIN SELECT RAISE(ABORT,'immutable receipt'); END""")
        for verb in ("INSERT", "UPDATE", "DELETE"):
            op.execute(f"""CREATE TRIGGER visibility_{name}_{verb} AFTER {verb} ON {name}
              BEGIN UPDATE visibility_clock SET tick=tick+1 WHERE id=1; END""")
    for name, actor, action in (
        ("ticket", "requester_id", "create_ticket"),
        ("application", "employee_id", "create_application"),
    ):
        op.execute(f"""CREATE TRIGGER bind_{name} BEFORE INSERT ON {name} WHEN NEW.origin!='confirmed'
            OR NOT EXISTS(SELECT 1 FROM confirmation WHERE id=NEW.confirmation_id AND status='committed'
            AND action='{action}' AND actor_id=NEW.{actor} AND result_ref=NEW.number)
            BEGIN SELECT RAISE(ABORT,'confirmation required'); END""")
        op.execute(f"""CREATE TRIGGER fixed_{name} BEFORE UPDATE OF number,origin,confirmation_id,{actor} ON {name} WHEN OLD.origin='confirmed' OR NEW.origin!=OLD.origin
            BEGIN SELECT RAISE(ABORT,'immutable binding'); END""")
        op.execute(f"""CREATE TRIGGER keep_{name} BEFORE DELETE ON {name} WHEN OLD.origin='confirmed'
            BEGIN SELECT RAISE(ABORT,'immutable binding'); END""")
    for verb in ("UPDATE", "DELETE"):
        op.execute(f"""CREATE TRIGGER keep_approval_{verb} BEFORE {verb} ON approval WHEN OLD.origin='confirmed'
        BEGIN SELECT RAISE(ABORT,'immutable approval'); END""")
    op.execute("""CREATE TRIGGER bind_approval BEFORE INSERT ON approval WHEN NEW.origin!='confirmed'
        OR NOT EXISTS(SELECT 1 FROM application WHERE number=NEW.application_id AND origin='confirmed')
        BEGIN SELECT RAISE(ABORT,'confirmed application required'); END""")


def downgrade() -> None:
    db = op.get_bind()
    if db.exec_driver_sql(
        "SELECT 1 FROM confirmation UNION ALL SELECT 1 FROM policy_rule LIMIT 1"
    ).first():
        raise RuntimeError("Restore matching backup before removing confirmations or rules")
    for name in (
        "bind_approval",
        "keep_approval_UPDATE",
        "keep_approval_DELETE",
        "bind_ticket",
        "bind_application",
        "fixed_ticket",
        "fixed_application",
        "keep_ticket",
        "keep_application",
    ):
        op.execute(f"DROP TRIGGER {name}")
    rebuild(False)
    for name in ("action_audit", "confirmation", "policy_rule"):
        op.drop_table(name)
