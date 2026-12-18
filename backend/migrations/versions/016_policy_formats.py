"""Allow policy PDF/DOCX versions. Rebuild the format check without touching rows."""

from alembic import op

revision = "016"
down_revision = "015"
OLD = "CHECK(format IN ('md','txt'))"
NEW = "CHECK(format IN ('md','txt','pdf','docx'))"


def rebuild(upgrade: bool) -> None:
    db = op.get_bind()
    original = db.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='document_version'"
    ).scalar_one()
    check = OLD if upgrade else NEW
    replacement = NEW if upgrade else OLD
    if original.count(check) != 1:
        raise RuntimeError("Unexpected document_version format constraint")
    ddl = original.replace(check, replacement)
    triggers = db.exec_driver_sql(
        "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name='document_version'"
    ).all()
    indexes = db.exec_driver_sql(
        """SELECT name,sql FROM sqlite_master WHERE type='index' AND tbl_name='document_version'
           AND sql IS NOT NULL"""
    ).all()
    if (
        upgrade
        and db.exec_driver_sql(
            "SELECT 1 FROM document_version WHERE format NOT IN ('md','txt') LIMIT 1"
        ).first()
    ):
        raise RuntimeError("No PDF/DOCX rows expected before this upgrade")
    if (
        not upgrade
        and db.exec_driver_sql(
            "SELECT 1 FROM document_version WHERE format NOT IN ('md','txt') LIMIT 1"
        ).first()
    ):
        raise RuntimeError("Restore a matching backup before removing PDF/DOCX versions")

    legacy = db.exec_driver_sql("PRAGMA legacy_alter_table").scalar_one()
    db.exec_driver_sql("PRAGMA legacy_alter_table=ON")
    try:
        db.exec_driver_sql("ALTER TABLE document_version RENAME TO prior_document_version")
        db.exec_driver_sql(ddl)
        columns = ",".join(
            row[1] for row in db.exec_driver_sql("PRAGMA table_info(prior_document_version)")
        )
        db.exec_driver_sql(
            f"INSERT INTO document_version({columns}) SELECT {columns} FROM prior_document_version"
        )
        db.exec_driver_sql("DROP TABLE prior_document_version")
        for _name, sql in indexes:
            db.exec_driver_sql(sql)
        for _name, sql in triggers:
            db.exec_driver_sql(sql)
    finally:
        db.exec_driver_sql(f"PRAGMA legacy_alter_table={legacy}")


def upgrade() -> None:
    rebuild(True)


def downgrade() -> None:
    rebuild(False)
