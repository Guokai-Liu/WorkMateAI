"""Offline observability, no retroactive grant to pre-migration conversations."""

from alembic import op

revision = "014"
down_revision = "013"


def upgrade() -> None:
    op.execute("""CREATE TABLE engineering_grant(
      principal TEXT PRIMARY KEY NOT NULL CHECK(principal='engineer'),scope TEXT NOT NULL CHECK(scope='north'))""")
    op.execute("INSERT INTO engineering_grant VALUES('engineer','north')")
    op.execute("""CREATE TABLE engineering_session(
      token_hash TEXT PRIMARY KEY NOT NULL,principal TEXT NOT NULL REFERENCES engineering_grant(principal) ON DELETE CASCADE,
      expires REAL NOT NULL)""")
    op.execute("""CREATE TABLE trace_request(
      request_id TEXT PRIMARY KEY NOT NULL,run_id TEXT NOT NULL REFERENCES agent_run(id),
      owner_id TEXT NOT NULL REFERENCES employee(id),scope TEXT NOT NULL,operation TEXT NOT NULL)""")
    op.execute("CREATE INDEX trace_by_run ON trace_request(run_id)")
    op.execute("""CREATE TABLE trace_span(
      run_id TEXT NOT NULL REFERENCES agent_run(id),seq INTEGER NOT NULL,stage TEXT NOT NULL,
      duration_ms INTEGER CHECK(duration_ms>=0),outcome TEXT NOT NULL,
      prompt_tokens INTEGER,completion_tokens INTEGER,total_tokens INTEGER,
      PRIMARY KEY(run_id,seq))""")
    for op_name in ("UPDATE", "DELETE", "INSERT"):
        op.execute(f"""CREATE TRIGGER tick_engineering_{op_name} AFTER {op_name} ON engineering_grant
        BEGIN UPDATE visibility_clock SET tick=tick+1 WHERE id=1; END""")


def downgrade() -> None:
    db = op.get_bind()
    if db.exec_driver_sql("""SELECT 1 FROM trace_request UNION ALL SELECT 1 FROM trace_span
    UNION ALL SELECT 1 FROM engineering_session UNION ALL SELECT 1 WHERE NOT EXISTS(SELECT 1 FROM engineering_grant) LIMIT 1""").first():
        raise RuntimeError("Restore matching backup before removing engineering history or grants")
    for name in ("trace_span", "trace_request", "engineering_session", "engineering_grant"):
        op.drop_table(name)
