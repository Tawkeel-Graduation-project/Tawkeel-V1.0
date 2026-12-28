"""The database part of ``GET /health/ready`` on a real database (SCRUM-444)."""

import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from services.llm.providers.mock import MockLLMProvider
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app import health
from app.auth.dependencies import get_current_user
from app.core import readiness as ready
from app.db import session as db_session
from app.db.models import LegalChunk, User
from app.db.vector_store import EMBEDDING_DIMENSIONS, add_legal_chunk
from app.main import app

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
        db_session.dispose_probe_engine()
        assert db_session._get_probe_engine.cache_info().currsize == 0
        db_session.dispose_probe_engine()  # nothing to do, and no new engine
        assert db_session._get_probe_engine.cache_info().currsize == 0
    finally:
        db_session._get_probe_engine.cache_clear()


def test_the_login_connection_is_free_while_the_checks_run(monkeypatch) -> None:
    engine = create_engine(
        test_db_url.replace("postgresql://", "postgresql+psycopg://", 1)
    )
    in_use = []

    def get_db():
        with Session(engine) as session:
            yield session

    def sign_in(db: Session = Depends(db_session.get_db)) -> User:
        db.execute(text("SELECT 1"))
        in_use.append(engine.pool.checkedout())
        return User(email="a@example.com", role="admin")

    def check_database(_factory):
        in_use.append(engine.pool.checkedout())
        return dict.fromkeys(ready.DATABASE_CHECKS, "ok")

    class Embedder:
        async def embed_query(self, _text: str) -> list[float]:
            return [0.1] * EMBEDDING_DIMENSIONS

    monkeypatch.setattr(health, "readiness", ready.Readiness())
    monkeypatch.setattr(ready, "check_database", check_database)
    app.dependency_overrides[db_session.get_db] = get_db
    app.dependency_overrides[get_current_user] = sign_in
    app.dependency_overrides[health.get_readiness_probes] = lambda: (
        Embedder,
        MockLLMProvider,
    )
    try:
        with TestClient(app) as client:
            assert client.get("/admin/health/ready").status_code == 200
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
    assert in_use == [1, 0]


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
