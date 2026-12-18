"""Local IT grants and atomic, unpublished document revisions."""

from alembic import op

revision = "003"
down_revision = "002"


def upgrade() -> None:
    for ddl in (
        """INSERT INTO employee(id,name) VALUES
        ('it_north','虚构北区经办人'), ('it_south','虚构南区经办人')""",
        "CREATE TABLE it_staff(employee_id TEXT NOT NULL PRIMARY KEY REFERENCES employee(id))",
        "INSERT INTO it_staff VALUES ('it_north'),('it_south')",
        """CREATE TABLE document_grant(
        employee_id TEXT NOT NULL REFERENCES it_staff(employee_id),
        scope TEXT NOT NULL CHECK(scope IN ('north','south')),
        PRIMARY KEY(employee_id,scope))""",
        "INSERT INTO document_grant VALUES ('it_north','north'),('it_south','south')",
        """CREATE TABLE document(
        id TEXT PRIMARY KEY NOT NULL, title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 120),
        scope TEXT NOT NULL CHECK(scope IN ('north','south')),
        category TEXT NOT NULL CHECK(category IN ('policy','guide')),
        created_by TEXT NOT NULL REFERENCES employee(id), created_at TEXT NOT NULL,
        version INTEGER NOT NULL CHECK(version>0), active_version_id TEXT,
        FOREIGN KEY(id,active_version_id) REFERENCES document_version(document_id,id))""",
        "CREATE INDEX document_page ON document(scope,created_at,id)",
        """CREATE TABLE document_version(
        id TEXT PRIMARY KEY NOT NULL, document_id TEXT NOT NULL REFERENCES document(id),
        revision INTEGER NOT NULL CHECK(revision>0), document_version INTEGER NOT NULL CHECK(document_version>0),
        created_by TEXT NOT NULL REFERENCES employee(id), created_at TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status='draft'), filename TEXT NOT NULL,
        format TEXT NOT NULL CHECK(format IN ('md','txt')), rule TEXT NOT NULL,
        raw_sha256 TEXT NOT NULL CHECK(length(raw_sha256)=64),
        byte_count INTEGER NOT NULL CHECK(byte_count BETWEEN 1 AND 2097152),
        chunk_count INTEGER NOT NULL CHECK(chunk_count BETWEEN 1 AND 1000),
        effective_from TEXT, effective_to TEXT, CHECK(effective_from<effective_to),
        UNIQUE(document_id,id), UNIQUE(document_id,revision), UNIQUE(document_id,document_version),
        UNIQUE(document_id,id,created_by))""",
        """CREATE TABLE document_original(
        id TEXT PRIMARY KEY NOT NULL, document_id TEXT NOT NULL, version_id TEXT NOT NULL UNIQUE,
        content BLOB NOT NULL CHECK(typeof(content)='blob' AND length(content) BETWEEN 1 AND 2097152),
        FOREIGN KEY(document_id,version_id) REFERENCES document_version(document_id,id))""",
        """CREATE TABLE chunk(
        id TEXT PRIMARY KEY NOT NULL, document_id TEXT NOT NULL, version_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL CHECK(ordinal BETWEEN 1 AND 1000),
        headings TEXT NOT NULL, first_paragraph INTEGER NOT NULL, last_paragraph INTEGER NOT NULL,
        start INTEGER NOT NULL, end INTEGER NOT NULL, source_start INTEGER NOT NULL, source_end INTEGER NOT NULL,
        byte_start INTEGER NOT NULL, byte_end INTEGER NOT NULL,
        text TEXT NOT NULL, text_sha256 TEXT NOT NULL CHECK(length(text_sha256)=64),
        CHECK(first_paragraph>0 AND first_paragraph<=last_paragraph),
        CHECK(start>=0 AND end-start BETWEEN 1 AND 400 AND end-start=length(text)),
        CHECK(source_start>=0 AND source_end>source_start AND byte_start>=0 AND byte_end>byte_start),
        UNIQUE(version_id,ordinal),
        FOREIGN KEY(document_id,version_id) REFERENCES document_version(document_id,id))""",
        """CREATE TABLE document_receipt(
        actor TEXT NOT NULL, operation TEXT NOT NULL, target TEXT NOT NULL, request_key TEXT NOT NULL,
        digest TEXT NOT NULL CHECK(length(digest)=64), document_id TEXT NOT NULL, version_id TEXT NOT NULL UNIQUE,
        PRIMARY KEY(actor,operation,target,request_key),
        CHECK((operation='create' AND target='collection') OR (operation='revise' AND target=document_id)),
        FOREIGN KEY(document_id,version_id,actor) REFERENCES document_version(document_id,id,created_by))""",
    ):
        op.execute(ddl)
    for table in ("document_version", "document_original", "chunk", "document_receipt"):
        for action in ("UPDATE", "DELETE"):
            op.execute(f"""CREATE TRIGGER immutable_{table}_{action} BEFORE {action} ON {table}
                BEGIN SELECT RAISE(ABORT, 'immutable draft'); END""")


def downgrade() -> None:
    db = op.get_bind()
    if db.exec_driver_sql("""SELECT 1 FROM document
        UNION ALL SELECT 1 FROM session WHERE employee_id IN ('it_north','it_south')
        UNION ALL SELECT 1 FROM conversation WHERE owner_id IN ('it_north','it_south')
        LIMIT 1""").first():
        raise RuntimeError(
            "Restore a matching backup before removing document data or IT identities"
        )
    for table in (
        "document_receipt",
        "chunk",
        "document_original",
        "document_version",
        "document",
        "document_grant",
        "it_staff",
    ):
        op.drop_table(table)
    op.execute("DELETE FROM employee WHERE id IN ('it_north','it_south')")
