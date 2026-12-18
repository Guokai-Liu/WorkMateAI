"""Keep 003 content frozen. Index attempts and first publication are separate facts."""

from alembic import op

revision = "004"
down_revision = "003"


def upgrade() -> None:
    if (
        op.get_bind()
        .exec_driver_sql("SELECT 1 FROM document WHERE active_version_id IS NOT NULL LIMIT 1")
        .first()
    ):
        raise RuntimeError("Unverified legacy pointer: reconcile offline before upgrade")
    for ddl in (
        "CREATE UNIQUE INDEX chunk_owner ON chunk(version_id,id,ordinal)",
        """CREATE TABLE index_generation(
          document_id TEXT NOT NULL, version_id TEXT NOT NULL, generation INTEGER NOT NULL CHECK(generation>0),
          actor TEXT NOT NULL REFERENCES employee(id), request_key TEXT NOT NULL,
          expected_version INTEGER NOT NULL, started REAL NOT NULL,
          profile TEXT NOT NULL, algorithm TEXT NOT NULL, dimension INTEGER NOT NULL,
          encoding TEXT NOT NULL, normalization TEXT NOT NULL,
          status TEXT NOT NULL CHECK(status IN ('indexing','ready','failed')),
          manifest TEXT, error TEXT, http_status INTEGER,
          PRIMARY KEY(version_id,generation), UNIQUE(actor,version_id,request_key),
          UNIQUE(version_id,generation,status),
          FOREIGN KEY(document_id,version_id) REFERENCES document_version(document_id,id),
          CHECK((status='ready')=(manifest IS NOT NULL)),
          CHECK((status='failed')=(error IS NOT NULL)),
          CHECK((status='indexing')=(http_status IS NULL)))""",
        "CREATE UNIQUE INDEX one_build ON index_generation(version_id) WHERE status='indexing'",
        """CREATE TABLE index_entry(
          version_id TEXT NOT NULL, generation INTEGER NOT NULL, chunk_id TEXT NOT NULL,
          ordinal INTEGER NOT NULL, vector BLOB NOT NULL CHECK(typeof(vector)='blob' AND length(vector)=128),
          PRIMARY KEY(version_id,generation,ordinal), UNIQUE(version_id,generation,chunk_id),
          FOREIGN KEY(version_id,generation) REFERENCES index_generation(version_id,generation),
          FOREIGN KEY(version_id,chunk_id,ordinal) REFERENCES chunk(version_id,id,ordinal))""",
        """CREATE TABLE publication(
          document_id TEXT PRIMARY KEY NOT NULL, version_id TEXT NOT NULL UNIQUE,
          generation INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'ready' CHECK(state='ready'),
          document_version INTEGER NOT NULL, published_at TEXT NOT NULL,
          actor TEXT NOT NULL REFERENCES employee(id), request_key TEXT NOT NULL,
          fingerprint TEXT NOT NULL, UNIQUE(actor,version_id,request_key),
          FOREIGN KEY(document_id,version_id) REFERENCES document_version(document_id,id),
          FOREIGN KEY(version_id,generation,state) REFERENCES index_generation(version_id,generation,status))""",
        """CREATE TRIGGER staging_only BEFORE INSERT ON index_entry
          WHEN NOT EXISTS (SELECT 1 FROM index_generation WHERE version_id=NEW.version_id
          AND generation=NEW.generation AND status='indexing')
          BEGIN SELECT RAISE(ABORT,'closed generation'); END""",
        """CREATE TRIGGER freeze_pointer BEFORE UPDATE OF active_version_id,scope,title,category ON document
          WHEN EXISTS(SELECT 1 FROM publication WHERE document_id=OLD.id)
          BEGIN SELECT RAISE(ABORT,'already published'); END""",
    ):
        op.execute(ddl)
    for table in ("publication", "index_entry", "index_generation"):
        for action in ("UPDATE", "DELETE"):
            when = (
                "WHEN OLD.status!='indexing'"
                if table == "index_generation" and action == "UPDATE"
                else ""
            )
            op.execute(f"""CREATE TRIGGER freeze_{table}_{action} BEFORE {action} ON {table}
                     {when} BEGIN SELECT RAISE(ABORT,'frozen index'); END""")


def downgrade() -> None:
    if op.get_bind().exec_driver_sql("SELECT 1 FROM index_generation LIMIT 1").first():
        raise RuntimeError("Restore matching backup before removing index data")
    op.execute("DROP TRIGGER freeze_pointer")
    for table in ("publication", "index_entry", "index_generation"):
        op.drop_table(table)
    op.execute("DROP INDEX chunk_owner")
