import logging
import math
import os
import signal
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from logging.config import fileConfig

from sqlalchemy import Connection, engine_from_config, pool, text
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
# How long one attempt waits for that turn.
MIGRATION_LOCK_TIMEOUT = os.environ.get("MIGRATION_LOCK_TIMEOUT") or "90s"
# All the waiting together, for the database to answer and for locks, over every
# attempt: each one gives the turn up and may have to wait for it again. Keep it
# shorter than the healthcheck's start_period (180s in docker-compose.yml): the
# container then stops with a clear error instead of being called unhealthy while
# it still waits.
MIGRATION_DEADLINE_SECONDS = float(os.environ.get("MIGRATION_DEADLINE_SECONDS") or 150)
# For the migrations' own locks. While a migration waits for a busy table, every
# new query on that table waits behind it: give up soon, let the app through, and
# try the whole upgrade again a little later.
TABLE_LOCK_SECONDS = 5
UPGRADE_ATTEMPTS = 5
RETRY_WAIT_SECONDS = 3
# PostgreSQL's SQLSTATEs for "someone else has the lock". After either one the whole
# transaction is rolled back, so the upgrade can start again.
LOCK_CONFLICTS = {
    "55P03": f"a table stayed locked for {TABLE_LOCK_SECONDS} seconds",  # lock_timeout
    "40P01": "a deadlock with another session",  # deadlock_detected
}
# Refused connections that end by themselves: the database is starting, stopping or
# recovering, or every connection is in use (of the server, the user or the database).
TEMPORARY_REFUSALS = (
    "the database system is",
    "sorry, too many clients already",
    "remaining connection slots are reserved",
    "too many connections for role",
    "too many connections for database",
)
# Errors of libpq itself, so without "FATAL", that only a change of the settings can
# fix. Any error that is not listed is tried again.
WRONG_SETTINGS = (
    "no password supplied",
    "server does not support SSL, but SSL was required",
    "invalid sslmode value",
    "invalid port number",
    "root certificate file",  # sslmode=verify-*, and the file does not exist
    "certificate verify failed",
    "does not match host name",
    "but not private key file",
    "channel binding required",
)
# One try to connect, for each address of the host: without it an unreachable host
# could hang for minutes.
CONNECT_TIMEOUT_SECONDS = 10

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
            "To run this older version on it (a rollback, or after a failed deploy) "
            "set ALLOW_UNKNOWN_DB_REVISION=true, see docs/setup.md.",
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
    """A migration could not lock a table in time, or PostgreSQL ended it to break a
    deadlock; everything was rolled back."""


def limit_lock_wait(connection: Connection, wanted_ms: int, deadline: float) -> None:
    """Wait for a lock at most ``wanted_ms`` (0: no limit of its own) and never past
    the deadline. Ends with the transaction."""
    left_ms = max(1, int((deadline - time.monotonic()) * 1000))
    connection.execute(
        text("SELECT set_config('lock_timeout', :wait, true)"),
        {"wait": f"{min(wanted_ms or left_ms, left_ms)}ms"},
    )


def database_is_away(exc: OperationalError) -> bool:
    """The connection failed because the database can't be reached, or it gave one of
    the TEMPORARY_REFUSALS. Any other answer ("FATAL: password authentication
    failed") and the WRONG_SETTINGS stay the same however long we wait.

    By the message, because a failed connection has no SQLSTATE."""
    message = str(exc.orig)
    if any(refusal in message for refusal in TEMPORARY_REFUSALS):
        return True
    return "FATAL" not in message and not any(
        wrong in message for wrong in WRONG_SETTINGS
    )


def connect(deadline: float) -> Connection:
    """Connect, and keep trying until the deadline while the database is away.
    Nothing has run yet, so trying again is always safe."""
    while True:
        left = math.ceil(deadline - time.monotonic())
        connectable = engine_from_config(
            config.get_section(config.config_ini_section, {}),
            prefix="sqlalchemy.",
            poolclass=pool.NullPool,
            connect_args={
                "connect_timeout": max(1, min(CONNECT_TIMEOUT_SECONDS, left))
            },
        )
        try:
            return connectable.connect()
        except OperationalError as exc:
            if not database_is_away(exc):
                raise
            if time.monotonic() + RETRY_WAIT_SECONDS >= deadline:
                logger.error(
                    "The database is still not available and there is no time left."
                )
                raise
            logger.warning(
                "The database is not available yet, trying again in %s seconds: %s",
                RETRY_WAIT_SECONDS,
                exc.orig,
            )
            time.sleep(RETRY_WAIT_SECONDS)


def migrate_once(deadline: float) -> None:
    """Wait for our turn, then migrate, all in one transaction."""
    with connect(deadline) as connection:
        context.configure(connection=connection, target_metadata=target_metadata)

        with context.begin_transaction():
            # lock_timeout also applies to advisory locks, so the short one for
            # tables is set after our turn has come. PostgreSQL reads the setting
            # ("90s", "5min") and gives it back in milliseconds.
            connection.execute(
                text("SELECT set_config('lock_timeout', :wait, true)"),
                {"wait": MIGRATION_LOCK_TIMEOUT},
            )
            turn_ms = connection.scalar(
                text("SELECT setting::int FROM pg_settings WHERE name = 'lock_timeout'")
            )
            limit_lock_wait(connection, turn_ms, deadline)
            connection.execute(
                text("SELECT pg_advisory_xact_lock(:id)"), {"id": MIGRATION_LOCK_ID}
            )
            limit_lock_wait(connection, int(TABLE_LOCK_SECONDS * 1000), deadline)
            try:
                if not database_is_newer():  # read under the lock
                    context.run_migrations()
            except OperationalError as exc:
                conflict = LOCK_CONFLICTS.get(getattr(exc.orig, "sqlstate", None))
                if conflict is None:
                    raise
                raise TableBusy(conflict) from exc


@contextmanager
def stop_cleanly() -> Iterator[None]:
    """SIGTERM ("docker stop") works like Ctrl-C: psycopg cancels the running
    statement and the transaction is rolled back, so PostgreSQL frees the locks now,
    not when it notices that we are gone."""
    if threading.current_thread() is not threading.main_thread():
        yield  # signals can only be handled there
        return
    previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def run_migrations_online() -> None:
    """Migrate, and try again when a table was busy or the database was away before
    we started. Any other error is final, also a connection lost halfway, running
    out of time while waiting for another container, and the overall deadline."""
    deadline = time.monotonic() + MIGRATION_DEADLINE_SECONDS
    for attempt in range(1, UPGRADE_ATTEMPTS + 1):
        try:
            return migrate_once(deadline)
        except TableBusy as exc:
            if attempt == UPGRADE_ATTEMPTS:
                raise
            if time.monotonic() + RETRY_WAIT_SECONDS >= deadline:
                logger.error("No time left for another attempt.")
                raise
            logger.warning(
                "The migration was undone: %s (attempt %d of %d). "
                "Trying again in %s seconds.",
                exc,
                attempt,
                UPGRADE_ATTEMPTS,
                RETRY_WAIT_SECONDS,
            )
            time.sleep(RETRY_WAIT_SECONDS)


if context.is_offline_mode():
    run_migrations_offline()
else:
    with stop_cleanly():
        run_migrations_online()
