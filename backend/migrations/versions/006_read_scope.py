"""Separate synthetic employee reading grants from IT management."""

from alembic import op

revision = "006"
down_revision = "005"


def upgrade() -> None:
    op.execute("""CREATE TABLE read_scope(
        employee_id TEXT NOT NULL REFERENCES employee(id),
        scope TEXT NOT NULL CHECK(scope IN ('north','south')),
        PRIMARY KEY(employee_id,scope))""")
    op.execute("INSERT INTO read_scope VALUES('lin','north'),('chen','south')")
    op.execute("""CREATE TABLE withdrawn_version(
        version_id TEXT PRIMARY KEY NOT NULL REFERENCES document_version(id))""")


def downgrade() -> None:
    db = op.get_bind()
    if db.exec_driver_sql("SELECT 1 FROM withdrawn_version LIMIT 1").first() or db.exec_driver_sql(
        "SELECT * FROM read_scope ORDER BY employee_id"
    ).all() != [("chen", "south"), ("lin", "north")]:
        raise RuntimeError("Restore matching backup before removing read policy")
    op.drop_table("withdrawn_version")
    op.drop_table("read_scope")
