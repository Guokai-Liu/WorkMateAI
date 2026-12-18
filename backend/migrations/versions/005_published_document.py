"""Reject inconsistent 004 publication metadata before protecting the master row."""

import json
from hashlib import sha256

from alembic import op

revision = "005"
down_revision = "004"


def upgrade() -> None:
    db = op.get_bind()
    error = "Inconsistent document in 004: reconcile offline using a verified backup"
    if (
        db.exec_driver_sql("PRAGMA foreign_key_check").first()
        or db.exec_driver_sql(
            """SELECT 1 FROM document d LEFT JOIN publication p ON p.document_id=d.id
           WHERE d.active_version_id IS NOT p.version_id
              OR p.document_version>d.version
              OR d.version != (SELECT count(*) FROM document_version WHERE document_id=d.id)
                             + (p.document_id IS NOT NULL) LIMIT 1"""
        ).first()
    ):
        raise RuntimeError(error)
    # The immutable 003 creation receipt binds the original title, scope and category.
    rows = db.exec_driver_sql(
        """SELECT d.title,d.scope,d.category,v.filename,v.effective_from,v.effective_to,
                  v.raw_sha256,r.digest
           FROM document d
           LEFT JOIN document_version v ON v.document_id=d.id AND v.revision=1
               AND v.created_by=d.created_by AND v.created_at=d.created_at
           LEFT JOIN document_receipt r ON r.version_id=v.id AND r.operation='create'"""
    )
    for record in rows.mappings():
        meta = dict(record)
        expected = meta.pop("digest")
        raw = meta.pop("raw_sha256")
        data = json.dumps([meta, raw], sort_keys=True, separators=(",", ":"))
        if sha256(data.encode()).hexdigest() != expected:
            raise RuntimeError(error)
    op.execute("""CREATE TRIGGER freeze_published_document BEFORE DELETE ON document
              WHEN EXISTS(SELECT 1 FROM publication WHERE document_id=OLD.id)
              BEGIN SELECT RAISE(ABORT,'already published'); END""")


def downgrade() -> None:
    if op.get_bind().exec_driver_sql("SELECT 1 FROM publication LIMIT 1").first():
        raise RuntimeError("Restore matching backup before removing publication protection")
    op.execute("DROP TRIGGER freeze_published_document")
