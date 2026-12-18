"""Only checked knowledge messages can own immutable claim anchors."""

from alembic import op

revision = "007"
down_revision = "006"


def upgrade() -> None:
    op.execute("""ALTER TABLE agent_run ADD COLUMN channel TEXT NOT NULL DEFAULT 'chat'
               CHECK(channel IN ('chat','knowledge'))""")
    op.execute("""CREATE TABLE knowledge_result(
        message_id TEXT PRIMARY KEY NOT NULL REFERENCES message(id),
        run_id TEXT NOT NULL UNIQUE REFERENCES agent_run(id),
        reason TEXT NOT NULL, claim_count INTEGER NOT NULL CHECK(claim_count BETWEEN 0 AND 10),
        seal TEXT NOT NULL CHECK(length(seal)=64),
        CHECK((reason='ok')=(claim_count>0)))""")
    op.execute("""CREATE TABLE citation(
        id TEXT PRIMARY KEY NOT NULL, message_id TEXT NOT NULL REFERENCES knowledge_result(message_id),
        claim_no INTEGER NOT NULL CHECK(claim_no>0), version_id TEXT NOT NULL,
        generation INTEGER NOT NULL, chunk_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
        start INTEGER NOT NULL CHECK(start>=0), end INTEGER NOT NULL CHECK(end>start),
        text_sha256 TEXT NOT NULL, UNIQUE(message_id,claim_no),
        FOREIGN KEY(version_id,generation,chunk_id) REFERENCES index_entry(version_id,generation,chunk_id),
        FOREIGN KEY(version_id,chunk_id,ordinal) REFERENCES chunk(version_id,id,ordinal))""")
    op.execute("""CREATE TRIGGER knowledge_no_delta BEFORE UPDATE OF partial_text ON agent_run
                  WHEN OLD.channel='knowledge' AND NEW.partial_text!=''
                  BEGIN SELECT RAISE(ABORT,'private draft'); END""")
    op.execute("""CREATE TRIGGER knowledge_safe_event BEFORE INSERT ON run_event
                  WHEN NEW.kind='message.delta' AND EXISTS(
                    SELECT 1 FROM agent_run WHERE id=NEW.run_id AND channel='knowledge')
                  BEGIN SELECT RAISE(ABORT,'private draft'); END""")


def downgrade() -> None:
    if (
        op.get_bind()
        .exec_driver_sql("SELECT 1 FROM agent_run WHERE channel='knowledge' LIMIT 1")
        .first()
    ):
        raise RuntimeError("Restore matching backup before removing knowledge dependencies")
    op.execute("DROP TRIGGER knowledge_safe_event")
    op.execute("DROP TRIGGER knowledge_no_delta")
    op.drop_table("citation")
    op.drop_table("knowledge_result")
    op.execute("ALTER TABLE agent_run DROP COLUMN channel")
