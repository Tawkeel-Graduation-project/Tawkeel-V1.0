"""The frontend (another origin) may call the API from the browser."""

from fastapi.testclient import TestClient

from app.main import app


def preflight(origin: str):
    with TestClient(app) as client:
        return client.options(
            "/auth/login",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,authorization",
            },
        )


def test_frontend_origin_is_allowed() -> None:
    resp = preflight("http://localhost:3000")
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert "authorization" in resp.headers["access-control-allow-headers"].lower()
    assert "access-control-allow-credentials" not in resp.headers


def test_frontend_may_send_the_guest_token_header() -> None:
    """POST /guest/claim (SCRUM-544) needs it; without it the browser blocks."""
    with TestClient(app) as client:
        resp = client.options(
            "/guest/claim",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,x-guest-token",
            },
        )
    assert resp.status_code == 200
    assert "x-guest-token" in resp.headers["access-control-allow-headers"].lower()


def test_other_origins_are_not() -> None:
    resp = preflight("https://evil.example")
    assert "access-control-allow-origin" not in resp.headers


def test_a_question_may_carry_its_idempotency_key() -> None:
    with TestClient(app) as client:
        resp = client.options(
            "/v1/client/chat",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,idempotency-key",
            },
        )
    assert resp.status_code == 200
    assert "idempotency-key" in resp.headers["access-control-allow-headers"].lower()


def test_frontend_can_read_retry_after() -> None:
    """SCRUM-572: without this the browser hides Retry-After, and the bell can't
    wait as long as a 429 asks."""
    with TestClient(app) as client:
        resp = client.get("/health", headers={"Origin": "http://localhost:3000"})
    assert resp.headers["access-control-expose-headers"] == "Retry-After"
