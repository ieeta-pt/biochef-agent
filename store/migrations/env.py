"""How Alembic reaches the database. Online only: a node migrates its own file."""

from alembic import context
from sqlmodel import SQLModel

import store.models  # noqa: F401  (registers the tables on the metadata)
from store import db
from store.errors import StoreError

if context.is_offline_mode():
    raise SystemExit("offline migrations are not supported")


def _check_references(ctx, **_):
    """Run as each migration ends, before it commits: one that leaves rows pointing
    at nothing is undone, and the database stays at the migration before it."""
    broken = ctx.connection.exec_driver_sql("PRAGMA foreign_key_check").all()
    if broken:
        tables = ", ".join(sorted({row[0] for row in broken}))
        raise StoreError(f"the migration is undone: rows of {tables} would point at "
                         f"rows that do not exist")


engine = db.make_engine(context.config.get_main_option("sqlalchemy.url"))

with engine.connect() as connection:
    # Rebuilding a table drops it, which foreign keys refuse while another table's
    # rows point at it: a run at its request, a message at its run. Off on this
    # connection only, and _check_references looks instead. SQLite ignores this
    # inside a transaction, so it goes straight to the driver.
    connection.connection.driver_connection.execute("PRAGMA foreign_keys=OFF")
    context.configure(
        connection=connection,
        target_metadata=SQLModel.metadata,
        # SQLite can only alter a table by rebuilding it.
        render_as_batch=True,
        compare_type=True,
        on_version_apply=_check_references,
    )
    with context.begin_transaction():
        context.run_migrations()

engine.dispose()
