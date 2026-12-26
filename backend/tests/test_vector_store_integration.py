"""Database integration tests for legal chunk storage and vector indexing."""

import os

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session

from app.db.models import LegalChunk
from app.db.vector_store import (
    EMBEDDING_DIMENSIONS,
    MAX_SEARCH_LIMIT,
    add_legal_chunk,
    search_legal_chunks,
)
from scripts.load_corpus import Article, replace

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


@pytest.fixture(scope="session")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    if "legal_chunks" not in inspect(engine).get_table_names():
        pytest.fail(
            "Database table 'legal_chunks' does not exist; run alembic upgrade head",
            pytrace=False,
        )
    yield engine
    engine.dispose()


@pytest.fixture
def db_session(test_engine):
    connection = test_engine.connect()
    transaction = connection.begin()
    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
    )
    yield session
    session.close()
    transaction.rollback()
    connection.close()


def make_embedding(*, first: float, second: float = 0.0) -> list[float]:
    return [first, second] + [0.0] * (EMBEDDING_DIMENSIONS - 2)


def make_chunk(name: str) -> LegalChunk:
    return LegalChunk(source_type="law", source_name=name, text=f"Text from {name}")


def test_store_and_search_legal_chunks_by_cosine_distance(db_session: Session) -> None:
    query = make_embedding(first=1.0)
    nearest = add_legal_chunk(db_session, make_chunk("nearest"), query)
    middle = add_legal_chunk(
        db_session, make_chunk("middle"), make_embedding(first=0.8, second=0.6)
    )
    farthest = add_legal_chunk(
        db_session, make_chunk("farthest"), make_embedding(first=-1.0)
    )
    db_session.add(make_chunk("without embedding"))
    db_session.flush()

    results = search_legal_chunks(db_session, query, limit=2)

    assert [chunk.id for chunk, _distance in results] == [nearest.id, middle.id]
    assert results[0][1] == pytest.approx(0.0)
    assert results[1][1] == pytest.approx(0.2)
    assert farthest.id not in {chunk.id for chunk, _distance in results}


@pytest.mark.parametrize("limit", [0, -1, True, 1.5, MAX_SEARCH_LIMIT + 1])
def test_search_rejects_invalid_limit_without_querying_database(
    db_session: Session, limit
) -> None:
    with pytest.raises(ValueError, match="integer from 1"):
        search_legal_chunks(db_session, make_embedding(first=1.0), limit=limit)


def test_cosine_hnsw_index_is_installed_with_matching_operator_class(test_engine):
    with test_engine.connect() as connection:
        definition = connection.scalar(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE tablename = 'legal_chunks' "
                "AND indexname = 'ix_legal_chunks_embedding_hnsw_cosine'"
            )
        )

    assert definition is not None
    normalized = definition.lower()
    assert "using hnsw" in normalized
    assert "vector_cosine_ops" in normalized
    assert "where (embedding is not null)" in normalized


def test_migration_head_includes_vector_index(test_engine):
    with test_engine.connect() as connection:
        revision = connection.scalar(text("SELECT version_num FROM alembic_version"))

    config = Config("alembic.ini")
    script = ScriptDirectory.from_config(config)
    head_revision = script.get_current_head()
    applied_revisions = [rev.revision for rev in script.walk_revisions()]

    assert revision == head_revision
    assert "9a0c317c9f11" in applied_revisions


class FixedEmbedder:
    def __init__(self, vectors: list[list[float]]) -> None:
        self.vectors = vectors

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return self.vectors


def _law_articles(session: Session) -> list[tuple[str, str]]:
    session.expire_all()
    rows = session.execute(
        text(
            "SELECT source_name, article_number FROM legal_chunks "
            "WHERE source_type = 'law' ORDER BY 1, 2"
        )
    )
    return [tuple(row) for row in rows]


def test_replace_swaps_all_law_articles_or_none(db_session: Session) -> None:
    db_session.execute(text("DELETE FROM legal_chunks"))
    old = make_chunk("old law")
    old.article_number = "1"
    add_legal_chunk(db_session, old, make_embedding(first=1.0))
    db_session.commit()
    new = [Article("new law", "1", "أ"), Article("new law", "2", "ب")]
    good = make_embedding(first=0.5)

    # The second article fails after the delete: everything rolls back.
    with pytest.raises(ValueError):
        replace(db_session, new, FixedEmbedder([good, [0.1]]))
    assert _law_articles(db_session) == [("old law", "1")]
    db_session.rollback()

    assert replace(db_session, new, FixedEmbedder([good, good])) == 1
    assert _law_articles(db_session) == [("new law", "1"), ("new law", "2")]
