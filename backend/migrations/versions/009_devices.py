"""Fictional device ownership and one private, read-only receipt per run."""

from alembic import op

revision = "009"
down_revision = "008"

SEED = [
    ("D-1001", "lin", "笔记本", "云杉 14", "2023-05-08", "active"),
    ("D-1002", "lin", "显示器", "海棠 27", "2024-06-20", "active"),
    ("D-1003", "lin", "平板", "云杉 11", "2022-04-01", "returned"),
    ("D-2001", "chen", "笔记本", "青松 16", "2025-09-16", "active"),
]


def upgrade() -> None:
    op.execute("""CREATE TABLE device(
        asset_no TEXT PRIMARY KEY NOT NULL CHECK(asset_no GLOB 'D-[0-9][0-9][0-9][0-9]'),
        holder_id TEXT NOT NULL REFERENCES employee(id),
        category TEXT NOT NULL CHECK(category IN ('笔记本','显示器','平板')),
        model TEXT NOT NULL CHECK(length(model) BETWEEN 1 AND 32),
        issued_on TEXT NOT NULL CHECK(date(issued_on) IS NOT NULL AND date(issued_on)=issued_on),
        status TEXT NOT NULL CHECK(status IN ('active','returned')))""")
    op.execute("CREATE INDEX device_holder ON device(holder_id,status,asset_no)")
    op.get_bind().exec_driver_sql("INSERT INTO device VALUES(?,?,?,?,?,?)", SEED)
    op.execute("""CREATE TABLE device_call(
        run_id TEXT PRIMARY KEY NOT NULL REFERENCES agent_run(id),
        tool_name TEXT NOT NULL CHECK(tool_name='list_my_devices'),
        owner_id TEXT NOT NULL REFERENCES employee(id),
        observed_at TEXT NOT NULL, observation TEXT NOT NULL)""")
    for action in ("INSERT", "UPDATE", "DELETE"):
        op.execute(f"""CREATE TRIGGER tick_device_{action} AFTER {action} ON device
           BEGIN UPDATE visibility_clock SET tick=tick+1 WHERE id=1; END""")
    op.execute("""CREATE TRIGGER private_devices BEFORE INSERT ON run_event
        WHEN NEW.kind='message.delta' AND EXISTS(
        SELECT 1 FROM agent_run WHERE id=NEW.run_id AND provider_name='DeviceAgent')
        BEGIN SELECT RAISE(ABORT,'private observation'); END""")


def downgrade() -> None:
    db = op.get_bind()
    if (
        db.exec_driver_sql("SELECT * FROM device ORDER BY asset_no").all() != SEED
        or db.exec_driver_sql("SELECT 1 FROM employee WHERE id='zhou'").first()
        or db.exec_driver_sql("SELECT 1 FROM device_call LIMIT 1").first()
        or db.exec_driver_sql(
            "SELECT 1 FROM agent_run WHERE provider_name='DeviceAgent' LIMIT 1"
        ).first()
    ):
        raise RuntimeError("Restore matching backup before removing device history")
    op.execute("DROP TRIGGER private_devices")
    op.drop_table("device_call")
    op.drop_table("device")
