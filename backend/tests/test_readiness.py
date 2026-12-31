"""``GET /health/ready`` and ``GET /admin/health/ready`` (SCRUM-444); no
database, model or network here."""

import asyncio
import io
import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.error
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from services.llm.exceptions import (
    LLMConfigurationError,
    ModelUnverifiedError,
)
from services.llm.providers.mock import MockLLMProvider
from services.rag.embedder import EmbeddingError

import app as app_package
import app.main as app_main
from app import health
from app.auth.dependencies import get_current_user
from app.core import readiness as ready
from app.core.config import Settings
from app.db.models import User
from app.db.session import get_db
from app.db.vector_store import EMBEDDING_DIMENSIONS
from app.health import get_readiness_probes
from app.main import app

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


def _sign_in(role: str) -> None:
    user = User(id=uuid.uuid4(), email=f"{role}@example.com", role=role)
    app.dependency_overrides[get_current_user] = lambda: user


@pytest.fixture
def get(monkeypatch):
    """Call the admin endpoint (or ``path``) with these parts; the database
    checks answer as given."""

    def call(
        embedder=None,
        provider=None,
        database=DATABASE_OK,
        times=1,
        path="/admin/health/ready",
    ):
        _sign_in("admin")
        monkeypatch.setattr(health, "readiness", ready.Readiness())
        monkeypatch.setattr(ready, "check_database", lambda _factory: dict(database))
        app.dependency_overrides[get_readiness_probes] = lambda: (
            lambda: embedder or Embedder(),
            lambda: provider or MockLLMProvider(),
        )
        with TestClient(app) as client:
            for _ in range(times):
                response = client.get(path)
        return response

    yield call
    app.dependency_overrides.clear()


def _ran_at(body: dict) -> datetime:
    """Take the time out of the answer; it must be recent and in UTC."""
    checked_at = datetime.fromisoformat(body.pop("checked_at"))
    assert timedelta(0) <= datetime.now(UTC) - checked_at < timedelta(minutes=1)
    return checked_at


def test_ready(get) -> None:
    response = get()
    assert response.status_code == 200
    body = response.json()
    _ran_at(body)
    assert body == {
        "status": "ready",
        "checks": DATABASE_OK | {"embeddings": "ok", "llm": "ok"},
    }


def test_the_public_answer_repeats_the_last_result_without_parts(get) -> None:
    for provider, code, status in (
        (MockLLMProvider(), 200, "ready"),
        (DownModel(), 503, "not_ready"),
    ):
        checked_at = _ran_at(get(provider=provider).json())
        response = TestClient(app).get("/health/ready")
        assert response.status_code == code
        body = response.json()
        assert _ran_at(body) == checked_at
        assert body == {"status": status}


def test_an_anonymous_request_never_runs_a_check(get, monkeypatch) -> None:
    """Not before the first check, and not when the last result is old."""
    monkeypatch.setattr(ready, "CACHE_SECONDS", 0)
    database = Mock(return_value=dict(DATABASE_OK))
    embedder, provider = Embedder(), Mock(wraps=MockLLMProvider())

    before = get(embedder=embedder, provider=provider, times=3, path="/health/ready")
    assert before.status_code == 503
    assert before.json() == {"status": "not_ready", "checked_at": None}
    assert embedder.calls == 0 and not provider.mock_calls

    get(embedder=embedder, provider=provider)
    monkeypatch.setattr(ready, "check_database", database)
    provider.reset_mock()
    for _ in range(3):
        assert TestClient(app).get("/health/ready").status_code == 200
    assert embedder.calls == 1
    assert not provider.mock_calls and not database.mock_calls


@pytest.mark.parametrize("mount", ["", "/v1"])
def test_only_admins_see_the_parts_and_others_start_no_check(
    get, monkeypatch, mount
) -> None:
    path, embedder = f"{mount}/admin/health/ready", Embedder()
    assert "checks" in get(embedder=embedder, path=path).json()
    assert embedder.calls == 1

    monkeypatch.setattr(health, "readiness", ready.Readiness())
    client = TestClient(app)
    for role in ("client", "lawyer"):
        _sign_in(role)
        assert client.get(path).status_code == 403
    app.dependency_overrides.pop(get_current_user)
    assert client.get(path).status_code == 401
    assert embedder.calls == 1


def test_both_endpoints_share_one_cached_result(get) -> None:
    embedder = Embedder()
    get(embedder=embedder)
    with TestClient(app) as client:
        for _ in range(5):
            assert client.get("/health/ready").json()["status"] == "ready"
    assert embedder.calls == 1


def test_the_public_endpoint_is_not_versioned_or_deprecated(get) -> None:
    assert "deprecation" not in get(path="/health/ready").headers
    assert TestClient(app).get("/v1/health/ready").status_code == 404


@pytest.mark.parametrize(
    ("app_env", "expected"), [("production", "failed"), ("development", "skipped")]
)
@pytest.mark.parametrize("folder", ["missing", "empty"])
def test_a_migration_check_that_cannot_run(
    monkeypatch, tmp_path, app_env, expected, folder
) -> None:
    if folder == "empty":
        (tmp_path / "empty" / "versions").mkdir(parents=True)
    monkeypatch.setattr(ready, "MIGRATIONS_DIR", tmp_path / folder)
    settings = Mock(is_production=app_env == "production")
    monkeypatch.setattr(ready, "get_settings", lambda: settings)
    checks = ready.check_database(MagicMock())
    assert checks["migrations"] == expected
    assert checks["database"] == "ok"


def test_the_migration_files_are_found_next_to_the_app_package() -> None:
    """The image has the same layout: /app/app and /app/alembic."""
    assert ready.MIGRATIONS_DIR == Path(app_package.__file__).parents[1] / "alembic"
    assert len(ready._expected_revisions()) == 1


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


def test_an_unverified_model_is_skipped_and_never_ok(get, caplog) -> None:
    class Unverified(MockLLMProvider):
        async def health_check(self) -> bool:
            raise ModelUnverifiedError("may not read models")

    with caplog.at_level(logging.WARNING):
        response = get(provider=Unverified())
    assert response.json()["checks"]["llm"] == "skipped"
    assert "llm skipped: may not read models" in caplog.text


def _stand_ins(monkeypatch, embedder: Embedder, provider=MockLLMProvider) -> None:
    monkeypatch.setattr(health, "readiness", ready.Readiness())
    monkeypatch.setattr(ready, "check_database", lambda _factory: dict(DATABASE_OK))
    monkeypatch.setattr(
        health, "get_readiness_probes", lambda: (lambda: embedder, provider)
    )


def test_the_running_app_becomes_ready_without_a_login(monkeypatch) -> None:
    _stand_ins(monkeypatch, Embedder())
    monkeypatch.setattr(app_main, "keep_readiness_fresh", health.keep_readiness_fresh)
    refuse = Mock(side_effect=AssertionError("the app's database pool was used"))
    monkeypatch.setitem(app.dependency_overrides, get_db, refuse)
    with TestClient(app) as client:
        deadline = time.monotonic() + 10
        while client.get("/health/ready").status_code != 200:
            assert time.monotonic() < deadline
            time.sleep(0.02)


@pytest.mark.anyio
async def test_the_timer_repeats_one_run_at_a_time_and_survives_errors(
    monkeypatch, caplog
) -> None:
    running, most, runs = 0, 0, 0

    class Counting(ready.Readiness):
        async def check(self, *parts):
            nonlocal running, most, runs
            runs += 1
            if runs == 2:
                raise RuntimeError("secret sk-1")
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.03)  # longer than the interval
            running -= 1

    monkeypatch.setattr(health, "readiness", Counting())
    settings = Mock(readiness_interval_seconds=0.01)
    monkeypatch.setattr(health, "get_settings", lambda: settings)
    monkeypatch.setattr(health, "get_readiness_probes", lambda: (Embedder, Mock()))
    async with health.keep_readiness_fresh():
        async with asyncio.timeout(10):
            while runs < 4:
                await asyncio.sleep(0.01)
    assert most == 1
    assert "did not run: RuntimeError" in caplog.text and "sk-1" not in caplog.text
    stopped = runs
    await asyncio.sleep(0.05)
    assert runs == stopped


@pytest.mark.parametrize("interval", [60, 600])
def test_an_old_result_is_not_ready(get, monkeypatch, interval) -> None:
    """Older than three intervals."""
    checked_at = get().json()["checked_at"]
    settings = Settings(readiness_interval_seconds=interval)
    monkeypatch.setattr(health, "get_settings", lambda: settings)
    client, now = TestClient(app), time.monotonic()
    for age, code, status in (
        (3 * interval - 5, 200, "ready"),
        (3 * interval + 5, 503, "not_ready"),
    ):
        last = (now - age, health.readiness.last)
        monkeypatch.setattr(health.readiness, "_last", last)
        response = client.get("/health/ready")
        assert response.status_code == code
        assert response.json() == {"status": status, "checked_at": checked_at}
        assert client.head("/health/ready").status_code == code


def test_a_working_timer_never_lets_a_result_get_too_old() -> None:
    assert Settings.model_fields["readiness_interval_seconds"].default == 60
    with pytest.raises(ValidationError):
        Settings(readiness_interval_seconds=59)
    shortest = 60  # the margin only grows with the interval
    oldest = shortest + ready.CACHE_SECONDS + ready.CHECK_TIMEOUT_SECONDS
    assert oldest < ready.MAX_AGE_INTERVALS * shortest


def test_head_gives_the_same_status_with_no_body_and_runs_no_check(
    get, monkeypatch
) -> None:
    embedder, provider = Embedder(), Mock(wraps=MockLLMProvider())
    client = TestClient(app)
    monkeypatch.setattr(health, "readiness", ready.Readiness())
    for prepare, code in (
        (lambda: None, 503),  # no check has run yet
        (lambda: get(embedder=embedder, provider=provider), 200),
        (lambda: get(embedder=embedder, provider=DownModel()), 503),
    ):
        prepare()
        app.dependency_overrides.clear()
        database = Mock()
        monkeypatch.setattr(ready, "check_database", database)
        provider.reset_mock()
        calls = embedder.calls
        for _ in range(3):
            response = client.head("/health/ready")
            assert (response.status_code, response.content) == (code, b"")
            assert client.get("/health/ready").status_code == code
        assert embedder.calls == calls
        assert not provider.mock_calls and not database.mock_calls


def test_head_does_not_widen_cors() -> None:
    response = TestClient(app).options(
        "/health/ready",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "HEAD",
        },
    )
    assert "HEAD" not in response.headers["access-control-allow-methods"]


HANGING_PROCESS = """
import asyncio, sys, time
from unittest.mock import Mock
from services.llm.providers.mock import MockLLMProvider
from app import health
from app.core import readiness as ready

class Stuck:
    async def embed_query(self, _text):
        print("stuck", flush=True)
        await asyncio.to_thread(time.sleep, 60)

ready.check_database = lambda _factory: time.sleep(60)
health.get_readiness_probes = lambda: (Stuck, MockLLMProvider)

async def main():
    async with health.keep_readiness_fresh():
        await asyncio.sleep(1)

asyncio.run(main())
print("end", flush=True)
"""


def test_a_stuck_check_does_not_hold_up_the_exit() -> None:
    """Docker kills the process 10 seconds after asking it to stop."""
    backend = Path(__file__).resolve().parents[1]
    path = os.pathsep.join((str(backend), str(backend.parent)))
    process = subprocess.Popen(
        [sys.executable, "-c", HANGING_PROCESS],
        cwd=backend,
        env=os.environ | {"PYTHONPATH": path},
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout.readline().strip() == "stuck"
        assert process.stdout.readline().strip() == "end"
        assert process.wait(timeout=8) == 0
    finally:
        process.kill()
        process.stdout.close()


def test_a_brief_openai_error_does_not_fail_the_embeddings(monkeypatch) -> None:
    vector = {"data": [{"index": 0, "embedding": [0.1] * EMBEDDING_DIMENSIONS}]}
    settings = Settings(
        embedding_provider="openai",
        openai_api_key="sk-1",
        llm_allow_unredacted=True,
        llm_retry_backoff_seconds=30,  # the chat's; the check has its own
    )
    monkeypatch.setattr(health, "get_settings", lambda: settings)
    monkeypatch.setattr("services.llm.providers.local.time.sleep", lambda _s: None)
    for errors, works in ((1, True), (2, False)):
        calls = []

        def urlopen(request, timeout, errors=errors, calls=calls):
            calls.append(timeout)
            if len(calls) <= errors:
                raise urllib.error.HTTPError(
                    request.full_url, 503, "busy", {}, io.BytesIO(b"{}")
                )
            return io.BytesIO(json.dumps(vector).encode())

        monkeypatch.setattr("urllib.request.urlopen", urlopen)
        build_embedder, _build_provider = get_readiness_probes()
        check = ready._embeddings(build_embedder)
        if works:
            asyncio.run(check)
        else:
            with pytest.raises(EmbeddingError):
                asyncio.run(check)
        assert calls == [5.0, 5.0]


def test_no_probe_thread_is_left_and_shutdown_disposes_the_engine(
    get, monkeypatch
) -> None:
    disposed = Mock()
    monkeypatch.setattr(app_main, "dispose_probe_engine", disposed)
    assert get().status_code == 200
    disposed.assert_called_once_with()
    deadline = time.monotonic() + 5
    while any(t.name.startswith("readiness-") for t in threading.enumerate()):
        assert time.monotonic() < deadline
        time.sleep(0.01)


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


def test_embeddings_get_time_for_a_cold_start(monkeypatch) -> None:
    """Ollama may have to load the model; OpenAI does not."""
    build_embedder, _build_provider = get_readiness_probes()
    assert build_embedder().timeout == 60.0 < ready.CHECK_TIMEOUT_SECONDS
    for configured, expected in ((120, 60), (60, 60), (20, 20)):
        settings = ready.embeddings_settings(Settings(llm_timeout_seconds=configured))
        assert settings.llm_timeout_seconds == expected
    online = ready.embeddings_settings(Settings(openai_timeout_seconds=30))
    assert online.openai_timeout_seconds == 5
    assert online.openai_total_deadline_seconds == 11 < ready.CHECK_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    "settings",
    [
        {"llm_provider": "local"},
        {"llm_provider": "openai", "openai_api_key": "sk-1", "openai_model": "m"},
    ],
)
def test_the_model_health_check_is_quick(monkeypatch, settings) -> None:
    """The provider's own timeout, which readiness lowers to 5 seconds."""
    configured = Settings(**settings)
    monkeypatch.setattr(health, "get_settings", lambda: configured)
    timeouts = []

    def urlopen(_request, timeout):
        timeouts.append(timeout)
        raise OSError

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    _build_embedder, build_provider = get_readiness_probes()
    assert asyncio.run(build_provider().health_check()) is False
    assert timeouts == [5.0]


@pytest.mark.parametrize("name", ["embeddings", "llm"])
def test_a_probe_that_cannot_be_built_is_a_failed_check(monkeypatch, name) -> None:
    """Wrong settings: 503 with the part's name, not a 500."""

    def refuse(_settings):
        raise LLMConfigurationError("OPENAI_API_KEY sk-1 is wrong")

    monkeypatch.setattr(health, "readiness", ready.Readiness())
    monkeypatch.setattr(ready, "check_database", lambda _factory: dict(DATABASE_OK))
    _sign_in("admin")
    builders = {
        "embeddings": ("get_chat_embedder", Embedder()),
        "llm": ("get_chat_provider", MockLLMProvider()),
    }
    for part, (function, working) in builders.items():
        build = refuse if part == name else lambda _settings, value=working: value
        monkeypatch.setattr(health, function, build)

    try:
        with TestClient(app) as client:
            response = client.get("/admin/health/ready")
    finally:
        app.dependency_overrides.clear()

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
    checker._database_probe.running.result(timeout=5)
    monkeypatch.setattr(ready, "CHECK_TIMEOUT_SECONDS", 5)
    assert await database() == "ok"  # it recovers, with a new probe
    assert len(started) == 2


class Hanging:
    """An embedder and a model in one: every call hangs until ``release``."""

    def __init__(self, how: str) -> None:
        self.how, self.calls, self.release = how, 0, threading.Event()

    async def _hang(self) -> None:
        self.calls += 1
        if self.how == "in to_thread":  # like the real ones: urllib in a thread
            await asyncio.to_thread(self.release.wait, 10)
        elif self.how == "blocking the loop":
            self.release.wait(10)

    async def embed_query(self, _text: str) -> list[float]:
        await self._hang()
        return [0.1] * EMBEDDING_DIMENSIONS

    async def health_check(self) -> bool:
        await self._hang()
        return True


@pytest.mark.anyio
@pytest.mark.parametrize("how", ["in to_thread", "blocking the loop"])
@pytest.mark.parametrize("name", ["embeddings", "llm"])
async def test_a_hung_probe_leaks_no_threads_and_is_not_repeated(
    monkeypatch, name, how
) -> None:
    monkeypatch.setattr(ready, "check_database", lambda _factory: dict(DATABASE_OK))
    monkeypatch.setattr(ready, "CHECK_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(ready, "CACHE_SECONDS", 0)
    checker, hanging = ready.Readiness(), Hanging(how)
    parts = {"embeddings": Embedder(), "llm": MockLLMProvider(), name: hanging}
    probe = getattr(checker, f"_{name}_probe")

    async def failed() -> list[str]:
        result = await checker.check(
            Mock(), lambda: parts["embeddings"], lambda: parts["llm"]
        )
        return [part for part, status in result.checks.items() if status == "failed"]

    try:
        assert await failed() == [name]  # the other parts still answer
        assert await failed() == [name]
        # Counted now: asyncio.run adds one thread to wait for the hung call.
        threads = threading.active_count()
        for _ in range(4):
            assert await failed() == [name]
        assert hanging.calls == 1
        assert threading.active_count() <= threads
    finally:
        hanging.release.set()
    await asyncio.to_thread(probe.running.exception, 5)
    monkeypatch.setattr(ready, "CHECK_TIMEOUT_SECONDS", 5)
    assert await failed() == []  # it recovers, with a new probe
    assert hanging.calls == 2


@pytest.mark.anyio
async def test_an_await_that_never_ends_is_cancelled(monkeypatch) -> None:
    """Nothing blocks the thread here, so the probe itself must end."""
    monkeypatch.setattr(ready, "check_database", lambda _factory: dict(DATABASE_OK))
    monkeypatch.setattr(ready, "CHECK_TIMEOUT_SECONDS", 0.2)
    checker = ready.Readiness()
    result = await checker.check(Mock(), lambda: Embedder(delay=60), MockLLMProvider)
    assert result.checks["embeddings"] == "failed"
    error = await asyncio.to_thread(checker._embeddings_probe.running.exception, 5)
    assert isinstance(error, TimeoutError)
