"""``GET /health/ready`` (SCRUM-444); no database, model or network here."""

import asyncio
import logging
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from services.llm.providers.mock import MockLLMProvider

import app.main as app_main
from app.core import readiness as ready
from app.db.vector_store import EMBEDDING_DIMENSIONS
from app.main import app, get_readiness_probes

DATABASE_OK = {"database": "ok", "migrations": "ok", "law_articles": "ok"}


class Embedder:
    def __init__(self, error: Exception | None = None, delay: float = 0) -> None:
        self.error, self.delay, self.calls = error, delay, 0

    async def embed_query(self, text: str) -> list[float]:
        self.calls += 1
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return [0.1] * EMBEDDING_DIMENSIONS


class DownModel(MockLLMProvider):
    async def health_check(self) -> bool:
        return False


@pytest.fixture
def get(monkeypatch):
    """Call the endpoint with these parts; the database checks answer as given."""

    def call(embedder=None, provider=None, database=DATABASE_OK, times=1):
        monkeypatch.setattr(app_main, "readiness", ready.Readiness())
        monkeypatch.setattr(ready, "check_database", lambda _factory: dict(database))
        app.dependency_overrides[get_readiness_probes] = lambda: (
            embedder or Embedder(),
            provider or MockLLMProvider(),
        )
        with TestClient(app) as client:
            for _ in range(times):
                response = client.get("/health/ready")
        return response

    yield call
    app.dependency_overrides.clear()


def test_ready(get) -> None:
    response = get()
    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": DATABASE_OK | {"embeddings": "ok", "llm": "ok"},
    }


def test_each_failure_is_reported_alone(get) -> None:
    cases = [
        ("embeddings", {"embedder": Embedder(OSError("x"))}),
        ("llm", {"provider": DownModel()}),
        ("law_articles", {"database": DATABASE_OK | {"law_articles": "failed"}}),
    ]
    for name, parts in cases:
        response = get(**parts)
        assert response.status_code == 503, name
        body = response.json()
        assert body["status"] == "not_ready"
        assert [k for k, v in body["checks"].items() if v == "failed"] == [name]


def test_skipped_is_not_a_failure(get) -> None:
    assert get(database=DATABASE_OK | {"migrations": "skipped"}).status_code == 200


def test_reasons_stay_out_of_the_response_and_secrets_out_of_the_log(
    get, caplog
) -> None:
    with caplog.at_level(logging.WARNING):
        response = get(embedder=Embedder(OSError("host db.internal key sk-1")))
    assert "sk-1" not in response.text + caplog.text
    assert "embeddings failed: OSError" in caplog.text


def test_a_slow_part_times_out(get, monkeypatch) -> None:
    monkeypatch.setattr(ready, "CHECK_TIMEOUT_SECONDS", 0.05)
    body = get(embedder=Embedder(delay=5)).json()
    assert body["checks"]["embeddings"] == "failed"


def test_results_are_reused(get, monkeypatch) -> None:
    embedder = Embedder()
    get(embedder=embedder, times=3)
    assert embedder.calls == 1
    monkeypatch.setattr(ready, "CACHE_SECONDS", 0)
    get(embedder=embedder, times=2)
    assert embedder.calls == 3


@pytest.mark.anyio
async def test_simultaneous_calls_share_one_run(monkeypatch) -> None:
    monkeypatch.setattr(ready, "check_database", lambda _factory: dict(DATABASE_OK))
    embedder, checker = Embedder(delay=0.05), ready.Readiness()
    await asyncio.gather(
        *(checker.check(Mock(), embedder, MockLLMProvider()) for _ in range(5))
    )
    assert embedder.calls == 1


def test_unreachable_database_fails_all_its_checks() -> None:
    checks = ready.check_database(Mock(side_effect=OSError("refused")))
    assert set(checks.values()) == {"failed"}


def test_probes_are_quick() -> None:
    embedder, _provider = get_readiness_probes()
    assert embedder.timeout == 5.0
