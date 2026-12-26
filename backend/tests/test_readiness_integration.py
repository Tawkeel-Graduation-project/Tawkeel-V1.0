"""The database part of ``GET /health/ready`` on a real database (SCRUM-444)."""

import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.core import readiness as ready
from app.db import session as db_session
from app.db.models import LegalChunk
from app.db.vector_store import EMBEDDING_DIMENSIONS, add_legal_chunk

test_db_url = os.environ.get("TEST_DATABASE_URL")
if not test_db_url:
    if os.environ.get("CI"):
        pytest.fail(
            "TEST_DATABASE_URL is required in CI but was not set.", pytrace=False
        )
    pytest.skip(
        "TEST_DATABASE_URL is not set; skipping database integration tests.",
        allow_module_level=True,
    )


@pytest.fixture
def connection():
    """Everything a test changes is rolled back."""
    engine = create_engine(
        test_db_url.replace("postgresql://", "postgresql+psycopg://", 1)
    )
    with engine.connect() as connection:
        transaction = connection.begin()
        connection.execute(text("DELETE FROM legal_chunks"))
        yield connection
        transaction.rollback()
    engine.dispose()


@pytest.fixture
def factory(connection):
    return sessionmaker(bind=connection, join_transaction_mode="create_savepoint")


def _add_article(factory) -> None:
    with factory() as session:
        add_legal_chunk(
            session,
            LegalChunk(source_type="law", source_name="قانون", text="نص"),
            [0.1] * EMBEDDING_DIMENSIONS,
        )
        session.commit()


def test_migrated_database_with_articles(factory) -> None:
    _add_article(factory)
    assert ready.check_database(factory) == {
        "database": "ok",
        "migrations": "ok",
        "law_articles": "ok",
    }


def test_the_probe_engine_has_time_limits_and_no_pool(monkeypatch) -> None:
    settings = Mock(
        sqlalchemy_database_url=test_db_url.replace(
            "postgresql://", "postgresql+psycopg://", 1
        )
    )
    monkeypatch.setattr(db_session, "get_settings", lambda: settings)
    db_session._get_probe_engine.cache_clear()
    try:
        with db_session.probe_session() as session:
            assert session.scalar(text("SHOW statement_timeout")) == "5s"
            assert session.scalar(text("SHOW timezone")) == "UTC"
            parameters = (
                session.connection().connection.driver_connection.info.get_parameters()
            )
            assert parameters["connect_timeout"] == "5"
            assert isinstance(session.get_bind().pool, NullPool)
    finally:
        db_session._get_probe_engine.cache_clear()


def test_empty_corpus_fails(factory) -> None:
    checks = ready.check_database(factory)
    assert checks["law_articles"] == "failed"
    assert (checks["database"], checks["migrations"]) == ("ok", "ok")


def test_old_or_missing_migrations(factory, connection, monkeypatch) -> None:
    _add_article(factory)
    connection.execute(text("UPDATE alembic_version SET version_num = 'older'"))
    checks = ready.check_database(factory)
    assert (checks["migrations"], checks["law_articles"]) == ("failed", "ok")
    monkeypatch.setattr(ready, "MIGRATIONS_DIR", Path("not-shipped"))
    assert ready.check_database(factory)["migrations"] == "skipped"
