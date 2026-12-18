"""Versioned publication facts, permanent tombstones and bounded deletion authority."""

import json
from hashlib import sha256

from alembic import op
from sqlalchemy import Connection

revision = "008"
down_revision = "007"

GUARDS = {
    "chunk": "immutable_chunk_DELETE",
    "document_original": "immutable_document_original_DELETE",
    "index_entry": "freeze_index_entry_DELETE",
}
FROZEN = ("withdrawn_version", "retirement", "withdrawal", "citation_shell", "answer_origin")


def publications(*, legacy: bool) -> None:
    # No inbound foreign keys. Preserve the complete 004 record, including its fingerprint.
    for trigger in ("freeze_pointer", "freeze_published_document"):
        op.execute(f"DROP TRIGGER {trigger}")
    key = "PRIMARY KEY" if legacy else ""
    op.execute(f"""CREATE TABLE releases(
          document_id TEXT {key} NOT NULL, version_id TEXT NOT NULL UNIQUE,
          generation INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'ready' CHECK(state='ready'),
          document_version INTEGER NOT NULL, published_at TEXT NOT NULL,
          actor TEXT NOT NULL REFERENCES employee(id), request_key TEXT NOT NULL,
          fingerprint TEXT NOT NULL, UNIQUE(actor,version_id,request_key),
          UNIQUE(document_id,document_version),
          FOREIGN KEY(document_id,version_id) REFERENCES document_version(document_id,id),
          FOREIGN KEY(version_id,generation,state) REFERENCES index_generation(version_id,generation,status))""")
    op.execute("INSERT INTO releases SELECT * FROM publication")
    op.execute("DROP TABLE publication")
    op.execute("ALTER TABLE releases RENAME TO publication")
    for action in ("UPDATE", "DELETE"):
        op.execute(f"""CREATE TRIGGER freeze_publication_{action} BEFORE {action} ON publication
            BEGIN SELECT RAISE(ABORT,'frozen index'); END""")
    op.execute("""CREATE TRIGGER freeze_published_document BEFORE DELETE ON document
          WHEN EXISTS(SELECT 1 FROM publication WHERE document_id=OLD.id)
          BEGIN SELECT RAISE(ABORT,'already published'); END""")
    columns = "active_version_id,scope,title,category" if legacy else "scope,title,category"
    op.execute(f"""CREATE TRIGGER freeze_pointer BEFORE UPDATE OF {columns} ON document
          WHEN EXISTS(SELECT 1 FROM publication WHERE document_id=OLD.id)
          BEGIN SELECT RAISE(ABORT,'already published'); END""")


def verify_answers(db: Connection) -> None:
    """Freeze the 007 wire format. Current question rules and grants are irrelevant."""
    # Start in both directions. The two unique keys on knowledge_result make
    # these checks one-to-one, including completed refusals with no anchors.
    if db.exec_driver_sql(
        """SELECT 1 FROM agent_run r LEFT JOIN knowledge_result k ON k.run_id=r.id
           WHERE r.channel='knowledge' AND r.status='completed' AND k.run_id IS NULL
           UNION ALL
           SELECT 1 FROM knowledge_result k WHERE NOT EXISTS (
             SELECT 1 FROM agent_run r
             JOIN message m ON m.id=r.output_message_id AND m.role='assistant'
             JOIN message u ON u.id=r.input_message_id AND u.role='user'
             WHERE r.id=k.run_id AND r.status='completed' AND r.channel='knowledge'
             AND m.id=k.message_id AND m.conversation_id=r.conversation_id
             AND u.conversation_id=r.conversation_id AND m.ordinal=u.ordinal+1)
           LIMIT 1"""
    ).first():
        raise RuntimeError("Reconcile legacy knowledge runs and outputs before upgrade")

    for mid, rid, reason, count, seal, text in db.exec_driver_sql(
        """SELECT k.message_id,k.run_id,k.reason,k.claim_count,k.seal,m.text
           FROM knowledge_result k JOIN message m ON m.id=k.message_id"""
    ):
        # Explicit column order is part of the original seal. A ready but
        # unpublished generation cannot establish historical ownership.
        anchors = [
            list(anchor)
            for anchor in db.exec_driver_sql(
                """SELECT a.id,a.message_id,a.claim_no,a.version_id,a.generation,
                   a.chunk_id,a.ordinal,a.start,a.end,a.text_sha256
                   FROM citation a JOIN publication p
                     ON p.version_id=a.version_id AND p.generation=a.generation
                   JOIN chunk c ON c.version_id=a.version_id AND c.id=a.chunk_id
                     AND c.text_sha256=a.text_sha256 AND a.end<=length(c.text)
                   WHERE a.message_id=? ORDER BY a.claim_no""",
                (mid,),
            )
        ]
        if len(anchors) != count or any(a[2] != n for n, a in enumerate(anchors, 1)):
            raise RuntimeError("Reconcile legacy publication and claim anchors before upgrade")
        encoded = json.dumps(
            [mid, rid, reason, text, anchors],
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        if sha256(encoded).hexdigest() != seal:
            raise RuntimeError("Reconcile legacy answer seal before upgrade")


def upgrade() -> None:
    db = op.get_bind()
    if (
        db.exec_driver_sql("PRAGMA foreign_key_check").first()
        or db.exec_driver_sql(
            """SELECT 1 FROM document d LEFT JOIN publication p ON d.id=p.document_id
        WHERE d.active_version_id IS NOT p.version_id OR p.document_version>d.version
        OR d.version != (SELECT count(*) FROM document_version WHERE document_id=d.id)
          + (p.document_id IS NOT NULL)
        UNION ALL SELECT 1 FROM withdrawn_version
        UNION ALL SELECT 1 FROM knowledge_result k
        WHERE k.claim_count != (SELECT count(*) FROM citation c WHERE c.message_id=k.message_id)
        OR (k.reason='ok' AND (SELECT count(DISTINCT version_id) FROM citation c WHERE c.message_id=k.message_id)!=1)
        LIMIT 1"""
        ).first()
    ):
        raise RuntimeError(
            "Reconcile legacy pointers, tombstones or missing dependencies before upgrade"
        )
    verify_answers(db)
    publications(legacy=False)
    for ddl in (
        """CREATE TABLE retirement(
           version_id TEXT PRIMARY KEY NOT NULL REFERENCES publication(version_id),
           successor TEXT NOT NULL UNIQUE REFERENCES publication(version_id), CHECK(version_id<>successor))""",
        """CREATE TABLE withdrawal(
           document_id TEXT NOT NULL REFERENCES document(id), version INTEGER NOT NULL,
           actor TEXT NOT NULL REFERENCES employee(id), request_key TEXT NOT NULL,
           digest TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(document_id,version),
           UNIQUE(document_id,actor,request_key))""",
        """CREATE TABLE cleanup_job(
           document_id TEXT NOT NULL, batch INTEGER NOT NULL,
           version_id TEXT NOT NULL REFERENCES withdrawn_version(version_id),
           generation INTEGER NOT NULL CHECK(generation>=0),
           target TEXT NOT NULL CHECK((target='content' AND generation=0) OR (target='vector' AND generation>0)),
           state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','running','failed','done')),
           attempts INTEGER NOT NULL DEFAULT 0, error TEXT,
           PRIMARY KEY(version_id,generation),
           FOREIGN KEY(document_id,version_id) REFERENCES document_version(document_id,id),
           FOREIGN KEY(document_id,batch) REFERENCES withdrawal(document_id,version))""",
        "CREATE INDEX queue_state ON cleanup_job(state,document_id,batch)",
        """CREATE TABLE answer_origin(
           message_id TEXT PRIMARY KEY NOT NULL REFERENCES knowledge_result(message_id),
           version_id TEXT NOT NULL REFERENCES document_version(id))""",
        "CREATE INDEX origins ON answer_origin(version_id)",
        "INSERT INTO answer_origin SELECT DISTINCT message_id,version_id FROM citation",
        """CREATE TRIGGER remember_origin AFTER INSERT ON citation WHEN NEW.claim_no=1
           BEGIN INSERT INTO answer_origin VALUES(NEW.message_id,NEW.version_id); END""",
        """CREATE TABLE citation_shell(
           id TEXT PRIMARY KEY NOT NULL, message_id TEXT NOT NULL REFERENCES knowledge_result(message_id),
           claim_no INTEGER NOT NULL, version_id TEXT NOT NULL REFERENCES withdrawn_version(version_id),
           chunk_id TEXT NOT NULL, generation INTEGER NOT NULL, ordinal INTEGER NOT NULL,
           start INTEGER NOT NULL,end INTEGER NOT NULL,text_sha256 TEXT NOT NULL,
           FOREIGN KEY(version_id,generation) REFERENCES index_generation(version_id,generation))""",
        """CREATE TRIGGER require_transition BEFORE UPDATE OF active_version_id ON document
        WHEN NEW.version!=OLD.version+1 OR NEW.active_version_id IS OLD.active_version_id
          OR (NEW.active_version_id IS NULL AND NOT EXISTS(
             SELECT 1 FROM cleanup_job WHERE version_id=OLD.active_version_id AND batch=NEW.version))
          OR (NEW.active_version_id IS NOT NULL AND (
            NOT EXISTS(SELECT 1 FROM publication WHERE document_id=OLD.id AND version_id=NEW.active_version_id
                        AND document_version=NEW.version)
            OR EXISTS(SELECT 1 FROM withdrawn_version WHERE version_id=NEW.active_version_id)
            OR (OLD.active_version_id IS NOT NULL AND NOT EXISTS(
               SELECT 1 FROM retirement WHERE version_id=OLD.active_version_id AND successor=NEW.active_version_id))))
        BEGIN SELECT RAISE(ABORT,'already published'); END""",
        """CREATE TRIGGER freeze_job_identity BEFORE UPDATE OF document_id,batch,version_id,generation,target ON cleanup_job
          BEGIN SELECT RAISE(ABORT,'fixed target'); END""",
        """CREATE TRIGGER preserve_job BEFORE DELETE ON cleanup_job
          BEGIN SELECT RAISE(ABORT,'fixed target'); END""",
    ):
        op.execute(ddl)
    # Readers can detect a publication or permission change across a WAL snapshot.
    op.execute(
        "CREATE TABLE visibility_clock(id INTEGER PRIMARY KEY CHECK(id=1), tick INTEGER NOT NULL)"
    )
    op.execute("INSERT INTO visibility_clock VALUES(1,0)")
    for table in (
        "publication",
        "withdrawn_version",
        "read_scope",
        "document_grant",
        "employee",
        "it_staff",
    ):
        for action in ("INSERT", "UPDATE", "DELETE"):
            op.execute(f"""CREATE TRIGGER tick_{table}_{action} AFTER {action} ON {table}
                BEGIN UPDATE visibility_clock SET tick=tick+1 WHERE id=1; END""")
    for table in FROZEN:
        for action in ("UPDATE", "DELETE"):
            op.execute(f"""CREATE TRIGGER protect_{table}_{action} BEFORE {action} ON {table}
               BEGIN SELECT RAISE(ABORT,'immutable fact'); END""")
    for table, trigger in GUARDS.items():
        generation = "OLD.generation" if table == "index_entry" else "0"
        op.execute(f"DROP TRIGGER {trigger}")
        op.execute(f"""CREATE TRIGGER {trigger} BEFORE DELETE ON {table}
           WHEN NOT EXISTS(SELECT 1 FROM cleanup_job j JOIN withdrawn_version w USING(version_id)
              WHERE j.version_id=OLD.version_id AND j.generation={generation} AND j.state='running')
           BEGIN SELECT RAISE(ABORT,'immutable draft'); END""")
        op.execute(f"""CREATE TRIGGER deny_revival_{table} BEFORE INSERT ON {table}
           WHEN EXISTS(SELECT 1 FROM withdrawn_version WHERE version_id=NEW.version_id)
           BEGIN SELECT RAISE(ABORT,'withdrawn'); END""")


def downgrade() -> None:
    db = op.get_bind()
    if db.exec_driver_sql(
        "SELECT 1 FROM withdrawal UNION ALL SELECT 1 FROM retirement LIMIT 1"
    ).first():
        raise RuntimeError("Restore matching backup before removing lifecycle records")
    for table, trigger in GUARDS.items():
        op.execute(f"DROP TRIGGER deny_revival_{table}")
        op.execute(f"DROP TRIGGER {trigger}")
        op.execute(f"""CREATE TRIGGER {trigger} BEFORE DELETE ON {table}
            BEGIN SELECT RAISE(ABORT,'immutable draft'); END""")
    for name in (
        "require_transition",
        "remember_origin",
        "protect_withdrawn_version_UPDATE",
        "protect_withdrawn_version_DELETE",
    ):
        op.execute(f"DROP TRIGGER {name}")
    for table in ("citation_shell", "answer_origin", "cleanup_job", "withdrawal", "retirement"):
        op.drop_table(table)
    for table in (
        "publication",
        "withdrawn_version",
        "read_scope",
        "document_grant",
        "employee",
        "it_staff",
    ):
        for action in ("INSERT", "UPDATE", "DELETE"):
            op.execute(f"DROP TRIGGER tick_{table}_{action}")
    op.drop_table("visibility_clock")
    publications(legacy=True)
