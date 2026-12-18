from alembic import op

revision = "002"
down_revision = "001"


def upgrade() -> None:
    for statement in [
        "INSERT INTO employee(id,name) VALUES ('lin','林知夏'),('chen','陈屿')",
        """CREATE TABLE session (
        token_hash TEXT PRIMARY KEY NOT NULL, employee_id TEXT NOT NULL REFERENCES employee(id),
        expires REAL NOT NULL)""",
        """CREATE TABLE conversation (
        id TEXT PRIMARY KEY NOT NULL, owner_id TEXT NOT NULL REFERENCES employee(id),
        title TEXT NOT NULL, updated_at TEXT NOT NULL)""",
        "CREATE INDEX recent ON conversation(owner_id,updated_at DESC,id DESC)",
        """CREATE TABLE message (
        id TEXT PRIMARY KEY NOT NULL, conversation_id TEXT NOT NULL REFERENCES conversation(id),
        ordinal INTEGER NOT NULL CHECK(ordinal>0), role TEXT NOT NULL CHECK(role IN ('assistant','user')),
        text TEXT NOT NULL, client_message_id TEXT, created_at TEXT NOT NULL,
        CHECK((role='user')=(client_message_id IS NOT NULL)),
        UNIQUE(conversation_id, ordinal), UNIQUE(conversation_id,client_message_id))""",
        """CREATE TABLE agent_run (
        id TEXT PRIMARY KEY NOT NULL, conversation_id TEXT NOT NULL REFERENCES conversation(id),
        input_message_id TEXT NOT NULL UNIQUE REFERENCES message(id),
        output_message_id TEXT UNIQUE REFERENCES message(id),
        status TEXT NOT NULL CHECK(status IN ('queued','running','completed','cancelled','failed','interrupted')),
        partial_text TEXT NOT NULL DEFAULT '', last_seq INTEGER NOT NULL DEFAULT 0,
        error TEXT, usage TEXT, attempts INTEGER NOT NULL DEFAULT 0, finish_reason TEXT,
        provider_mode TEXT NOT NULL, provider_name TEXT NOT NULL, model_alias TEXT NOT NULL, config_id TEXT NOT NULL,
        created_at REAL NOT NULL, started_at REAL, ended_at REAL,
        CHECK((status='completed')=(output_message_id IS NOT NULL)))""",
        "CREATE UNIQUE INDEX one_active ON agent_run(conversation_id) WHERE status IN ('queued','running')",
        "CREATE INDEX ready ON agent_run(status,created_at)",
        """CREATE TABLE run_event (
        run_id TEXT NOT NULL REFERENCES agent_run(id), seq INTEGER NOT NULL, kind TEXT NOT NULL,
        payload TEXT NOT NULL, created_at REAL NOT NULL, PRIMARY KEY(run_id,seq))""",
        """CREATE TABLE idempotency_record (
        actor TEXT NOT NULL REFERENCES employee(id), operation TEXT NOT NULL, target TEXT NOT NULL,
        request_key TEXT NOT NULL, digest TEXT NOT NULL, resource TEXT NOT NULL,
        PRIMARY KEY(actor,operation,target,request_key))""",
    ]:
        op.execute(statement)


def downgrade() -> None:
    for table in (
        "idempotency_record",
        "run_event",
        "agent_run",
        "message",
        "conversation",
        "session",
    ):
        op.drop_table(table)
    op.execute("DELETE FROM employee WHERE id IN ('lin','chen')")
