"""Database engine and session dependency."""

from collections.abc import Generator
from functools import lru_cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import get_settings


@lru_cache
def get_engine() -> Engine:
    """Create and cache the SQLAlchemy engine lazily from application settings."""
    return create_app_engine(get_settings().sqlalchemy_database_url)


def create_app_engine(url: str) -> Engine:
    """An engine whose every connection uses the UTC session time zone.

    Naive timestamp columns are filled by ``now()``, which writes the session's
    local time; pinning UTC keeps them UTC, as the API assumes (SCRUM-359).
    """
    return create_engine(
        url,
        pool_pre_ping=True,
        hide_parameters=True,  # SQL errors must not log users' questions
        connect_args={"options": "-c timezone=UTC"},
    )


@lru_cache
def get_session_factory() -> sessionmaker[Session]:
    """Create and cache the session factory bound to the lazy engine."""
    return sessionmaker(
        bind=get_engine(),
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


@lru_cache
def _get_probe_engine() -> Engine:
    """For ``GET /health/ready`` only (SCRUM-444). It has no pool, so it neither
    waits for nor takes the app's connections, and every step has a time limit:
    connecting, each statement, and a server that stops answering."""
    return create_engine(
        get_settings().sqlalchemy_database_url,
        poolclass=NullPool,
        connect_args={
            "connect_timeout": 5,
            "options": "-c timezone=UTC -c statement_timeout=5000",
            # Milliseconds and seconds; ignored where the system has no support.
            "tcp_user_timeout": 5000,
            "keepalives_idle": 5,
            "keepalives_interval": 2,
            "keepalives_count": 2,
        },
    )


def probe_session() -> Session:
    return Session(_get_probe_engine())


def dispose_probe_engine() -> None:
    """At shutdown; a later ``probe_session`` makes a new engine."""
    if _get_probe_engine.cache_info().currsize:
        _get_probe_engine().dispose()
        _get_probe_engine.cache_clear()


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency that yields a database session.

    Rolls back on error and always closes the session.
    """
    session_factory = get_session_factory()
    session = session_factory()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
