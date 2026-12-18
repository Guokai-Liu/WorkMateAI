"""Bounded, read-only offline tasks. No change to historical run constraints."""

from alembic import op

revision = "012"
down_revision = "011"


def upgrade() -> None:
    op.execute("""CREATE TABLE assistant_task(
        root TEXT PRIMARY KEY NOT NULL REFERENCES agent_run(id),
        decisions INTEGER NOT NULL DEFAULT 0 CHECK(decisions BETWEEN 0 AND 6),
        attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts BETWEEN 0 AND 8),
        replies INTEGER NOT NULL DEFAULT 0 CHECK(replies BETWEEN 0 AND 3),
        elapsed REAL NOT NULL DEFAULT 0 CHECK(elapsed>=0))""")
    op.execute("""CREATE TABLE assistant_turn(
        run_id TEXT PRIMARY KEY NOT NULL REFERENCES agent_run(id),
        root TEXT NOT NULL REFERENCES assistant_task(root),
        parent_run_id TEXT UNIQUE REFERENCES assistant_turn(run_id),
        depth INTEGER NOT NULL CHECK(depth BETWEEN 0 AND 3),
        context TEXT NOT NULL,
        phase TEXT NOT NULL DEFAULT 'active' CHECK(phase IN
          ('active','waiting_input','completed','cancelled','failed','interrupted')),
        outcome TEXT, expires REAL, seal TEXT, UNIQUE(root,depth))""")
    op.execute("""CREATE TABLE tool_call(
        run_id TEXT NOT NULL REFERENCES assistant_turn(run_id),
        step INTEGER NOT NULL CHECK(step BETWEEN 1 AND 8),
        attempt INTEGER NOT NULL DEFAULT 1 CHECK(attempt=1),
        tool_name TEXT NOT NULL,args_digest TEXT NOT NULL, result_digest TEXT,
        status TEXT NOT NULL CHECK(status IN ('running','ok','failed','cancelled','interrupted')),
        duration_ms INTEGER NOT NULL DEFAULT 0, error_code TEXT,
        PRIMARY KEY(run_id,step,attempt))""")


def downgrade() -> None:
    if op.get_bind().exec_driver_sql("SELECT 1 FROM assistant_task LIMIT 1").first():
        raise RuntimeError("Restore matching backup before removing task history")
    for name in ("tool_call", "assistant_turn", "assistant_task"):
        op.drop_table(name)
