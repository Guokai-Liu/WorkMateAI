from alembic import op

revision = "001"
down_revision = None


def upgrade() -> None:
    op.execute("""CREATE TABLE employee(
        id TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
    )""")


def downgrade() -> None:
    op.drop_table("employee")
