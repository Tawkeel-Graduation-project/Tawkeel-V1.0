"""GET /health/ready: the database check behind the uptime monitor (SCRUM-601)."""

import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.core import readiness
from app.core.config import get_settings
from app.main import app

READY = (200, {"status": "ready"})
NOT_READY = (503, {"status": "unavailable"})


@pytest.fixture
def database(monkeypatch):
    """database(url) points the check at another database."""

    def point_at(url: str) -> None:
        settings = get_settings().model_copy(update={"database_url": url})
        monkeypatch.setattr(readiness, "get_settings", lambda: settings)

    monkeypatch.setattr(readiness, "_probe", None)
    return point_at


@pytest.fixture
def client():
    with TestClient(app) as client:
        yield client


@pytest.fixture
def silent_server():
    """Accepts connections and never answers, like a database that hangs."""
    accepted = []
    with socket.create_server(("127.0.0.1", 0), backlog=50) as server:

        def accept() -> None:
            while True:
                try:
                    accepted.append(server.accept()[0])
                except OSError:
                    return

        threading.Thread(target=accept, daemon=True).start()
        yield server.getsockname()[1], accepted
        server.shutdown(socket.SHUT_RDWR)
    for connection in accepted:
        connection.close()


def _get(client) -> tuple[int, dict]:
    response = client.get("/health/ready")
    return response.status_code, response.json()


@pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL") and not os.environ.get("CI"),
    reason="TEST_DATABASE_URL is not set",
)
def test_scrum_601_ready_when_the_database_answers(client, database) -> None:
    database(os.environ["TEST_DATABASE_URL"])
    assert _get(client) == READY
    # Uptime monitors often send HEAD.
    head = client.head("/health/ready")
    assert (head.status_code, head.content) == (200, b"")


def test_scrum_601_503_when_the_database_is_down(
    client, database, caplog, monkeypatch
) -> None:
    monkeypatch.setattr(readiness.logger, "disabled", False)
    database("postgresql://secret_user:secret_password@127.0.0.1:1/secret_db")

    response = client.get("/health/ready")  # no Authorization header

    assert (response.status_code, response.json()) == NOT_READY
    assert client.head("/health/ready").status_code == 503
    assert "Readiness check failed (OperationalError)" in caplog.text
    for private in ("secret", "127.0.0.1", "refused"):
        assert private not in response.text + str(response.headers) + caplog.text


def test_scrum_601_503_soon_when_the_database_hangs(
    client, database, silent_server
) -> None:
    port, _ = silent_server
    database(f"postgresql://u:p@127.0.0.1:{port}/d")
    started = time.monotonic()
    assert _get(client) == NOT_READY
    assert time.monotonic() - started < readiness.TIMEOUT_SECONDS + 1
    # The check itself ends too, so the next one can start.
    assert readiness._probe[1].result(timeout=1.5) is False


def test_scrum_601_503_soon_even_if_the_check_never_ends(
    client, database, monkeypatch
) -> None:
    never = threading.Event()
    monkeypatch.setattr(readiness, "_database_answers", lambda: never.wait(6))
    database("postgresql://unused")
    started = time.monotonic()
    assert _get(client) == NOT_READY
    assert time.monotonic() - started < readiness.TIMEOUT_SECONDS + 1
    never.set()


def test_scrum_601_many_callers_share_one_connection_outside_the_pool(
    client, database, silent_server, monkeypatch
) -> None:
    def pool_used():
        raise AssertionError("the app's connection pool must not be used")

    monkeypatch.setattr("app.db.session.get_engine", pool_used)
    monkeypatch.setattr("app.db.session.get_session_factory", pool_used)
    port, accepted = silent_server
    database(f"postgresql://u:p@127.0.0.1:{port}/d")

    with ThreadPoolExecutor(30) as callers:
        waiting = [callers.submit(_get, client) for _ in range(30)]
        time.sleep(0.3)
        started = time.monotonic()
        assert client.get("/health").status_code == 200  # the API still answers
        assert time.monotonic() - started < 1
        assert [w.result() for w in waiting] == [NOT_READY] * 30

    assert len(accepted) == 1


def test_scrum_601_the_result_is_reused_for_a_few_seconds(
    client, database, monkeypatch
) -> None:
    calls = []
    monkeypatch.setattr(readiness, "_database_answers", lambda: not calls.append(1))
    database("postgresql://unused")
    assert [_get(client) for _ in range(5)] == [READY] * 5
    assert len(calls) == 1

    monkeypatch.setattr(readiness, "REUSE_SECONDS", 0)
    assert _get(client) == READY
    assert len(calls) == 2


def test_scrum_601_liveness_does_not_depend_on_the_database(client, database) -> None:
    database("postgresql://u:p@127.0.0.1:1/d")
    response = client.get("/health")
    assert (response.status_code, response.json()) == (200, {"status": "ok"})
