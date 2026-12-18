"""One synthetic job template. No modifications to prior approvals or seed events."""

from alembic import op

revision = "015"
down_revision = "014"
NODES = ["prepare", "eligibility", "pickup", "license"]
EDGES = [("pickup", "prepare"), ("license", "pickup"), ("license", "eligibility")]
TABLES = (
    "onboard_node",
    "onboard_edge",
    "onboard_review",
    "onboard_receipt",
    "stock_issue",
    "software_grant",
)


def upgrade() -> None:
    db = op.get_bind()
    op.execute("""CREATE TABLE onboard_node(
        node TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL REFERENCES employee(id),
        version INTEGER NOT NULL DEFAULT 1 CHECK(version IN (1,2)))""")
    op.execute("""CREATE TABLE onboard_edge(
        node TEXT NOT NULL REFERENCES onboard_node(node),
        required TEXT NOT NULL REFERENCES onboard_node(node), PRIMARY KEY(node,required))""")
    if db.exec_driver_sql("SELECT 1 FROM employee WHERE id='lin'").first():
        db.exec_driver_sql(
            "INSERT INTO onboard_node(node,owner) VALUES(?,'lin')", [(n,) for n in NODES]
        )
        db.exec_driver_sql("INSERT INTO onboard_edge VALUES(?,?)", EDGES)
    op.execute("""CREATE TABLE onboard_review(
        id TEXT PRIMARY KEY NOT NULL,node TEXT NOT NULL REFERENCES onboard_node(node),
        actor TEXT NOT NULL REFERENCES employee(id), request_key TEXT NOT NULL,
        version INTEGER NOT NULL, payload TEXT NOT NULL,expires INTEGER NOT NULL,
        UNIQUE(actor,node,request_key),UNIQUE(id,node,actor))""")
    op.execute("""CREATE TABLE onboard_receipt(
        id TEXT PRIMARY KEY NOT NULL, review_id TEXT NOT NULL UNIQUE,
        node TEXT NOT NULL,actor TEXT NOT NULL,request_key TEXT NOT NULL,
        decision TEXT NOT NULL CHECK(decision IN ('confirm','cancel')),completed_at TEXT NOT NULL,
        UNIQUE(actor,node,request_key),FOREIGN KEY(review_id,node,actor) REFERENCES onboard_review(id,node,actor))""")
    op.execute("CREATE UNIQUE INDEX onboard_once ON onboard_receipt(node) WHERE decision='confirm'")
    op.execute("""CREATE TABLE stock_issue(
        application_id TEXT PRIMARY KEY NOT NULL REFERENCES application(number),
        receipt TEXT NOT NULL UNIQUE REFERENCES onboard_receipt(id),
        sku TEXT NOT NULL REFERENCES inventory(sku),owner TEXT NOT NULL REFERENCES employee(id),
        asset TEXT NOT NULL UNIQUE REFERENCES device(asset_no),issued_on TEXT NOT NULL,
        on_hand_before INTEGER NOT NULL,reserved_before INTEGER NOT NULL,
        delta INTEGER NOT NULL CHECK(delta=-1 AND on_hand_before>=reserved_before AND reserved_before>0))""")
    op.execute("""CREATE TABLE software_grant(
        receipt TEXT PRIMARY KEY NOT NULL REFERENCES onboard_receipt(id),
        owner TEXT NOT NULL REFERENCES employee(id),asset TEXT NOT NULL REFERENCES stock_issue(asset),
        software TEXT NOT NULL,UNIQUE(asset,software))""")
    for t in TABLES:
        for action in ("INSERT", "UPDATE", "DELETE"):
            op.execute(f"""CREATE TRIGGER tick_{t}_{action} AFTER {action} ON {t}
              BEGIN UPDATE visibility_clock SET tick=tick+1 WHERE id=1; END""")
            if t in TABLES[2:] and action != "INSERT":
                op.execute(f"""CREATE TRIGGER keep_{t}_{action} BEFORE {action} ON {t}
                  BEGIN SELECT RAISE(ABORT,'immutable evidence'); END""")


def downgrade() -> None:
    db = op.get_bind()
    present = db.exec_driver_sql("SELECT 1 FROM employee WHERE id='lin'").first()
    if (
        any(db.exec_driver_sql(f"SELECT 1 FROM {t} LIMIT 1").first() for t in TABLES[2:])
        or db.exec_driver_sql("SELECT * FROM onboard_node ORDER BY node").all()
        != sorted((n, "lin", 1) for n in NODES if present)
        or db.exec_driver_sql("SELECT * FROM onboard_edge ORDER BY node,required").all()
        != sorted(EDGES if present else [])
    ):
        raise RuntimeError("Restore matching backup before removing onboarding history")
    for t in reversed(TABLES):
        op.drop_table(t)
