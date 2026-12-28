import logging
import os
import time
from logging.config import fileConfig

from sqlalchemy import Engine, engine_from_config, pool, text
from sqlalchemy.exc import OperationalError

from alembic import context
from app.db.base import Base

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Migrations need the owner of the tables. MIGRATION_DATABASE_URL (optional)
# connects as that user, so the app's own user can have fewer rights.
url = os.environ.get("MIGRATION_DATABASE_URL") or os.environ["DATABASE_URL"]
url = url.replace("postgresql://", "postgresql+psycopg://", 1)
# "%" is special in an ini value, and common in a URL-encoded password.
config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

# Containers migrate as they start (SCRUM-599), so two can try at once. The
# second waits here, then finds nothing left to do. Any fixed number works.
MIGRATION_LOCK_ID = 599_599
# How long to wait for that turn. Keep it shorter than the healthcheck's
# start_period (180s in docker-compose.yml): the container then stops with this
# error instead of being called unhealthy while it still waits.
MIGRATION_LOCK_TIMEOUT = os.environ.get("MIGRATION_LOCK_TIMEOUT") or "90s"
# For the migrations' own locks. While a migration waits for a busy table, every
# new query on that table waits behind it: give up soon, let the app through, and
# try the whole upgrade again a little later.
TABLE_LOCK_TIMEOUT = "5s"
UPGRADE_ATTEMPTS = 5
RETRY_WAIT_SECONDS = 3
LOCK_NOT_AVAILABLE = "55P03"  # PostgreSQL's SQLSTATE for a lock_timeout

logger = logging.getLogger("alembic.env")

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def database_is_newer() -> bool:
    """The database is at a revision this code does not have. That is a rollback
    to an older image, or the wrong database, so Alembic stops with its usual
    error unless ALLOW_UNKNOWN_DB_REVISION=true (docs/setup.md, rollback)."""
    known = {script.revision for script in context.script.walk_revisions()}
    unknown = set(context.get_context().get_current_heads()) - known
    if not unknown:
        return False
    revisions = ", ".join(sorted(unknown))
    if os.environ.get("ALLOW_UNKNOWN_DB_REVISION", "").strip().lower() != "true":
        logger.error(
            "The database is at revision %s, which this version does not know. "
            "For a deliberate rollback set ALLOW_UNKNOWN_DB_REVISION=true.",
            revisions,
        )
        return False  # run_migrations raises
    logger.warning(
        "The database is at revision %s, which this version does not know. "
        "No migrations were applied (ALLOW_UNKNOWN_DB_REVISION=true).",
        revisions,
    )
    return True


class TableBusy(Exception):
    """A migration could not lock a table in time; everything was rolled back."""


def migrate_once(connectable: Engine) -> None:
    """Wait for our turn, then migrate, all in one transaction."""
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)

        with context.begin_transaction():
            # lock_timeout also applies to advisory locks, so the short one for
            # tables is set after our turn has come. All end with the transaction.
            connection.execute(
                text("SELECT set_config('lock_timeout', :wait, true)"),
                {"wait": MIGRATION_LOCK_TIMEOUT},
            )
            connection.execute(
                text("SELECT pg_advisory_xact_lock(:id)"), {"id": MIGRATION_LOCK_ID}
            )
            connection.execute(text(f"SET LOCAL lock_timeout = '{TABLE_LOCK_TIMEOUT}'"))
            try:
                if not database_is_newer():  # read under the lock
                    context.run_migrations()
            except OperationalError as exc:
                if getattr(exc.orig, "sqlstate", None) == LOCK_NOT_AVAILABLE:
                    raise TableBusy("a table stayed locked") from exc
                raise


def run_migrations_online() -> None:
    """Migrate, and try again when a table was busy. Running out of time while
    waiting for another container is final: that wait is long already."""
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    for attempt in range(1, UPGRADE_ATTEMPTS + 1):
        try:
            return migrate_once(connectable)
        except TableBusy:
            if attempt == UPGRADE_ATTEMPTS:
                raise
            logger.warning(
                "A table stayed locked for %s (attempt %d of %d); nothing was "
                "changed. Trying again in %s seconds.",
                TABLE_LOCK_TIMEOUT,
                attempt,
                UPGRADE_ATTEMPTS,
                RETRY_WAIT_SECONDS,
            )
            time.sleep(RETRY_WAIT_SECONDS)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
