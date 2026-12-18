from alembic import context

from workmate.db import connect, database_path

engine = connect(context.config.attributes.get("database") or database_path())
connection = engine.connect()
try:
    # SQLite ignores PRAGMA foreign_keys changes inside a transaction. Table
    # rebuilds need FK enforcement off for the duration of the migration and a
    # full check before commit. Application connections still enable FKs.
    connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
    connection.exec_driver_sql("BEGIN IMMEDIATE")
    try:
        context.configure(connection=connection, transactional_ddl=True)
        with context.begin_transaction():
            context.run_migrations()
        if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
            raise RuntimeError("foreign key mismatch after migrations")
        connection.exec_driver_sql("COMMIT")
    except BaseException:
        connection.exec_driver_sql("ROLLBACK")
        raise
finally:
    connection.close()
    engine.dispose()
