"""``GET /health/ready`` (SCRUM-444); no database, model or network here."""

import asyncio
import logging
import threading
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from services.llm.exceptions import LLMConfigurationError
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
            lambda: embedder or Embedder(),
            lambda: provider or MockLLMProvider(),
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
        *(checker.check(Mock(), lambda: embedder, MockLLMProvider) for _ in range(5))
    )
    assert embedder.calls == 1


def test_unreachable_database_fails_all_its_checks() -> None:
    checks = ready.check_database(Mock(side_effect=OSError("refused")))
    assert set(checks.values()) == {"failed"}


def test_probes_are_quick() -> None:
    build_embedder, _build_provider = get_readiness_probes()
    assert build_embedder().timeout == 5.0


@pytest.mark.parametrize("name", ["embeddings", "llm"])
def test_a_probe_that_cannot_be_built_is_a_failed_check(monkeypatch, name) -> None:
    """Wrong settings: 503 with the part's name, not a 500."""

    def refuse(_settings):
        raise LLMConfigurationError("OPENAI_API_KEY sk-1 is wrong")

    monkeypatch.setattr(app_main, "readiness", ready.Readiness())
    monkeypatch.setattr(ready, "check_database", lambda _factory: dict(DATABASE_OK))
    builders = {
        "embeddings": ("get_chat_embedder", Embedder()),
        "llm": ("get_chat_provider", MockLLMProvider()),
    }
    for part, (function, working) in builders.items():
        build = refuse if part == name else lambda _settings, value=working: value
        monkeypatch.setattr(app_main, function, build)

    with TestClient(app) as client:
        response = client.get("/health/ready")

    assert response.status_code == 503
    checks = response.json()["checks"]
    assert [part for part, status in checks.items() if status == "failed"] == [name]
    assert "sk-1" not in response.text


@pytest.mark.anyio
async def test_no_second_database_probe_while_one_is_running(monkeypatch) -> None:
    release, started = threading.Event(), []

    def stuck(_factory):
        started.append(threading.get_ident())
        release.wait(10)
        return dict(DATABASE_OK)

    monkeypatch.setattr(ready, "check_database", stuck)
    monkeypatch.setattr(ready, "CHECK_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(ready, "CACHE_SECONDS", 0)
    checker = ready.Readiness()

    async def database() -> str:
        result = await checker.check(Mock(), Embedder, MockLLMProvider)
        return result.checks["database"]

    try:
        assert [await database() for _ in range(3)] == ["failed"] * 3
        assert len(started) == 1
    finally:
        release.set()
    checker._probe.result(timeout=5)
    monkeypatch.setattr(ready, "CHECK_TIMEOUT_SECONDS", 5)
    assert await database() == "ok"  # it recovers, with a new probe
    assert len(started) == 2
