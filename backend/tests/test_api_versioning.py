"""Every API route answers the same under /v1 and at its old path (SCRUM-568).

No database: dependencies are mocked, as in test_legal_consent.py.
"""

import re
import time
import uuid
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from unittest.mock import Mock

import pytest
from api_routes import MOUNTS, api_operations
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.auth.account_email import EmailRateLimiter, get_email_rate_limiter
from app.auth.ai_rate_limit import AIRateLimiter, get_ai_rate_limiter
from app.auth.dependencies import get_current_user
from app.auth.guest_abuse import GuestAbuseLimiter, get_guest_abuse_limiter
from app.auth.rate_limit import InMemoryRateLimiter, get_login_rate_limiter
from app.auth.security import create_access_token
from app.core.config import Settings
from app.core.readiness import ReadinessDetails
from app.core.versioning import (
    UNVERSIONED_ONLY,
    UnversionedDeprecationMiddleware,
    without_version,
)
from app.db.models import User
from app.db.session import get_db
from app.guest.dependencies import get_guest_session
from app.guest.router import get_captcha_verifier
from app.health import readiness
from app.main import app

AREAS = {
    "admin",
    "audit",
    "auth",
    "client",
    "credits",
    "guest",
    "lawyer",
    "legal",
    "llm",
    "me",
    "notifications",
    "retrieval",
    "tools",
}
SECRET = "S3cretValue"
OPERATIONS = [op for op in api_operations() if op[1] not in UNVERSIONED_ONLY]


def _user(role: str = "client") -> User:
    return User(
        id=uuid.uuid4(),
        email=f"{role}@example.com",
        full_name="مستخدم",
        role=role,
        password_hash="x",
        created_at=datetime(2026, 12, 1, 9, 0),
    )


@pytest.fixture
def db():
    db = Mock(spec=Session)
    db.scalars.return_value.all.return_value = []
    db.scalar.return_value = None
    return db


@pytest.fixture
def client(db):
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app, raise_server_exceptions=False) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


def _area(path: str) -> str:
    return path.split("/")[1]


def _concrete(path: str, value: str | None = None) -> str:
    return re.sub(r"\{[^}]+\}", value or str(uuid.UUID(int=1)), path)


# --- the two mounts -----------------------------------------------------------------


def test_schema_lists_each_route_once_under_v1() -> None:
    app.openapi_schema = None
    paths = app.openapi()["paths"]
    assert {"/health", "/health/ready"} <= paths.keys()
    assert all(p.startswith("/v1/") for p in paths.keys() - UNVERSIONED_ONLY)
    ids = [op["operationId"] for methods in paths.values() for op in methods.values()]
    assert len(ids) == len(set(ids))
    assert len(OPERATIONS) >= 75
    assert {_area(path) for _, path in OPERATIONS} >= AREAS


def test_both_paths_run_the_same_handler() -> None:
    """Every operation, matched by the real app; stopped at authentication."""
    scopes = []

    async def recording_app(scope, receive, send):
        scopes.append(scope)
        await app(scope, receive, send)

    def refuse():
        raise HTTPException(401)

    for dependency in (get_db, get_current_user):
        app.dependency_overrides[dependency] = refuse
    try:
        client = TestClient(recording_app, raise_server_exceptions=False)
        different = []
        for method, path in OPERATIONS:
            answers = []
            for mount in MOUNTS:
                resp = client.request(method, mount + _concrete(path))
                endpoint = scopes[-1].get("endpoint")
                assert endpoint is not None, (method, mount + path)
                answers.append((endpoint, resp.status_code, resp.content))
            if answers[0] != answers[1]:
                different.append((method, path))
    finally:
        app.dependency_overrides.clear()
    assert different == []


def test_health_and_docs_stay_unversioned(client, monkeypatch) -> None:
    ready = ReadinessDetails(status="ready", checks={})
    monkeypatch.setattr(readiness, "_last", (time.monotonic(), ready))
    for path in sorted(UNVERSIONED_ONLY):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert not {"deprecation", "sunset"} & set(resp.headers), path
        assert client.get(f"/v1{path}").status_code == 404, path


@pytest.mark.parametrize(
    ("role", "method", "path", "expected"),
    [
        ("client", "GET", "/auth/me", 200),
        ("client", "GET", "/me/account", 200),
        ("client", "GET", "/me/consents", 200),
        ("client", "GET", "/legal/terms", 200),
        ("client", "GET", "/client/requests", 200),
        ("client", "GET", "/client/nope", 404),
        ("client", "GET", f"/client/intakes/{uuid.UUID(int=1)}", 404),
        ("client", "GET", "/lawyer/requests", 403),
        ("client", "GET", "/admin/lawyers", 403),
        ("client", "GET", "/llm/health", 403),
        ("client", "DELETE", "/auth/login", 405),
        ("client", "POST", "/retrieval/search", 422),
        ("client", "POST", "/auth/verify-email", 422),
        ("client", "GET", "/guest/session", 401),
    ],
)
def test_same_answer_on_both_paths(client, role, method, path, expected) -> None:
    user = _user(role)
    app.dependency_overrides[get_current_user] = lambda: user
    old, new = (client.request(method, mount + path) for mount in MOUNTS)
    assert old.status_code == new.status_code == expected, old.text
    assert old.content == new.content


# --- submitted values never come back in a 422 ----------------------------------------


@pytest.mark.parametrize("mount", MOUNTS)
def test_validation_errors_hide_submitted_values_in_every_area(client, mount) -> None:
    """Send the secret as every path and query parameter and as the body."""
    acting = {}
    app.dependency_overrides[get_current_user] = lambda: acting["user"]
    app.dependency_overrides[get_guest_session] = lambda: Mock(device_hash="d")
    roles = {"lawyer": "lawyer", "admin": "admin", "llm": "admin"}
    spec = app.openapi()["paths"]
    checked, leaks = set(), []
    for method, path in OPERATIONS:
        acting["user"] = _user(roles.get(_area(path), "client"))
        operation = spec[f"/v1{path}"][method.lower()]
        query = {
            p["name"]: SECRET
            for p in operation.get("parameters", [])
            if p["in"] == "query"
        }
        body = {"json": SECRET} if "requestBody" in operation else {}
        resp = client.request(
            method, mount + _concrete(path, SECRET), params=query, **body
        )
        if resp.status_code == 422:
            checked.add(_area(path))
            if SECRET in resp.text:
                leaks.append((method, path))
    assert leaks == []
    # These take only a free-text name in the path (404 if unknown): no 422.
    assert checked == AREAS - {"legal", "tools"}


@pytest.mark.parametrize("mount", MOUNTS)
def test_a_rejected_login_does_not_echo_the_password(client, mount) -> None:
    resp = client.post(
        f"{mount}/auth/login", json={"email": "a@example.com", "password": SECRET * 20}
    )
    assert resp.status_code == 422
    assert SECRET not in resp.text
    assert set(resp.json()["detail"][0]) == {"loc", "msg", "type"}


# --- one session and one rate-limit budget --------------------------------------------


@pytest.mark.parametrize(("first", "second"), [MOUNTS, MOUNTS[::-1]])
def test_a_token_and_its_logout_count_on_both_paths(client, db, first, second) -> None:
    user = _user()
    db.scalar.return_value = user
    headers = {"Authorization": f"Bearer {create_access_token(str(user.id))}"}
    for mount in MOUNTS:
        assert client.get(f"{mount}/me/account", headers=headers).status_code == 200
    assert client.post(f"{first}/auth/logout", headers=headers).status_code == 204
    for mount in (second, first):
        assert client.get(f"{mount}/me/account", headers=headers).status_code == 401


def _alternate(client, path: str, count: int, **request) -> list[int]:
    return [
        client.post(MOUNTS[i % 2] + path, **request).status_code for i in range(count)
    ]


def test_login_failures_share_one_limit(client) -> None:
    limiter = InMemoryRateLimiter(max_failures_per_email=2)
    app.dependency_overrides[get_login_rate_limiter] = lambda: limiter
    body = {"email": "a@example.com", "password": "wrong-password"}
    assert _alternate(client, "/auth/login", 4, json=body) == [401, 401, 429, 429]


def test_emailed_links_share_one_limit(client) -> None:
    limiter = EmailRateLimiter(
        per_email=AIRateLimiter(max_requests=2, window_seconds=60),
        per_ip=AIRateLimiter(max_requests=50, window_seconds=60),
    )
    app.dependency_overrides[get_email_rate_limiter] = lambda: limiter
    body = {"email": "a@example.com"}
    assert _alternate(client, "/auth/forgot-password", 4, json=body) == [
        202,
        202,
        429,
        429,
    ]


def test_ai_calls_share_one_limit(client) -> None:
    user = _user()
    app.dependency_overrides[get_current_user] = lambda: user
    limiter = AIRateLimiter(max_requests=2, window_seconds=60)
    app.dependency_overrides[get_ai_rate_limiter] = lambda: limiter
    statuses = _alternate(client, "/client/chat", 4, json={"question": ""})
    # An empty question is refused, but it still counts.
    assert statuses == [422, 422, 429, 429]


def test_guest_sessions_share_one_limit(client) -> None:
    limiter = GuestAbuseLimiter(session_ip_limit=2, session_device_limit=50)
    app.dependency_overrides[get_guest_abuse_limiter] = lambda: limiter
    app.dependency_overrides[get_captcha_verifier] = lambda: None
    body = {"device_id": "device-0123456789abcdef"}
    statuses = _alternate(client, "/guest/session", 4, json=body)
    assert statuses[2:] == [429, 429]
    assert 429 not in statuses[:2]


# --- headers ------------------------------------------------------------------------


def test_unversioned_responses_are_marked_deprecated(client) -> None:
    app.dependency_overrides[get_current_user] = _user
    for method, path, status in (
        ("GET", "/auth/me", 200),
        ("GET", "/lawyer/requests", 403),
        ("POST", "/auth/login", 422),
        ("DELETE", "/auth/login", 405),
    ):
        old, new = (client.request(method, mount + path) for mount in MOUNTS)
        assert old.status_code == status
        stamp = re.fullmatch(r"@(\d+)", old.headers["deprecation"])
        deprecated = datetime.fromtimestamp(int(stamp[1]), UTC)
        assert deprecated == datetime(2026, 12, 25, tzinfo=UTC)
        assert old.headers["sunset"] == "Mon, 15 Feb 2027 00:00:00 GMT"
        assert parsedate_to_datetime(old.headers["sunset"]) > deprecated
        assert old.headers["link"] == f'</v1{path}>; rel="successor-version"'
        assert not {"deprecation", "sunset", "link"} & set(new.headers)


def test_link_keeps_the_path_encoded_and_drops_the_query(client) -> None:
    resp = client.get("/legal/a%0D%0AX-Evil:%201?token=secret")
    assert resp.status_code == 404
    assert resp.headers["link"] == (
        '</v1/legal/a%0D%0AX-Evil%3A%201>; rel="successor-version"'
    )
    assert "x-evil" not in resp.headers


@pytest.mark.parametrize("sent_encoded", [True, False])
def test_link_encodes_characters_that_would_end_the_url(client, sent_encoded) -> None:
    async def server(scope, receive, send):
        if scope["type"] == "http" and not sent_encoded:
            # A server passes on what the client sent, even unencoded.
            scope["raw_path"] = scope["path"].encode()
        await app(scope, receive, send)

    resp = TestClient(server).get("/legal/a%3E%3B%2C%22%20مادة")

    assert resp.status_code == 404
    assert resp.headers["link"] == (
        '</v1/legal/a%3E%3B%2C%22%20%D9%85%D8%A7%D8%AF%D8%A9>; rel="successor-version"'
    )


# --- served under a prefix (ASGI root_path) -------------------------------------------


@pytest.fixture
def prefixed(client):
    return TestClient(app, root_path="/api", raise_server_exceptions=False)


# Servers put root_path in front of the path; some proxies set it but send the
# path without it. The router accepts both.
@pytest.mark.parametrize("sent", ["/api", ""])
def test_root_path_does_not_hide_the_version(prefixed, sent) -> None:
    old = prefixed.get(f"{sent}/auth/me")
    new = prefixed.get(f"{sent}/v1/auth/me")
    assert old.status_code == new.status_code == 401
    assert old.headers["link"] == '</api/v1/auth/me>; rel="successor-version"'
    assert "deprecation" in old.headers
    assert not {"deprecation", "sunset", "link"} & set(new.headers)
    health = prefixed.get(f"{sent}/health")
    assert health.status_code == 200 and "deprecation" not in health.headers


@pytest.mark.parametrize("mount", MOUNTS)
@pytest.mark.parametrize("sent", ["/api", ""])
def test_root_path_does_not_turn_off_redaction(prefixed, sent, mount) -> None:
    resp = prefixed.post(
        f"{sent}{mount}/auth/login",
        json={"email": "a@example.com", "password": SECRET * 20},
    )
    assert resp.status_code == 422
    assert SECRET not in resp.text
    assert set(resp.json()["detail"][0]) == {"loc", "msg", "type"}


def test_unknown_urls_are_not_called_deprecated(client) -> None:
    for path in ("/", "/nope", "/auth/nope", "/v1/nope", "/v10/auth/me"):
        resp = client.get(path)
        assert resp.status_code == 404
        assert "deprecation" not in resp.headers, path


@pytest.mark.parametrize("mount", MOUNTS)
def test_cors_and_security_headers_on_both_paths(client, mount) -> None:
    origin = {"Origin": "http://localhost:3000"}
    preflight = client.options(
        f"{mount}/auth/login",
        headers={
            **origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,authorization",
        },
    )
    assert preflight.status_code == 200
    resp = client.get(f"{mount}/auth/me", headers=origin)
    assert resp.status_code == 401
    assert resp.headers["access-control-allow-origin"] == origin["Origin"]
    assert resp.headers["x-frame-options"] == "DENY"
    assert "default-src 'none'" in resp.headers["content-security-policy"]


# --- settings and helpers -------------------------------------------------------------


def test_sunset_date_is_configurable(monkeypatch) -> None:
    monkeypatch.delenv("API_UNVERSIONED_SUNSET", raising=False)
    assert Settings(_env_file=None).api_unversioned_sunset == date(2027, 2, 15)
    monkeypatch.setenv("API_UNVERSIONED_SUNSET", "2027-06-30")
    sunset = Settings(_env_file=None).api_unversioned_sunset
    middleware = UnversionedDeprecationMiddleware(app, sunset=sunset)
    assert middleware.sunset == "Wed, 30 Jun 2027 00:00:00 GMT"
    # RFC 9745: the sunset can't be before the deprecation.
    monkeypatch.setenv("API_UNVERSIONED_SUNSET", "2026-12-24")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_without_version() -> None:
    assert without_version("/v1/auth/login") == "/auth/login"
    for path in ("/auth/login", "/v1", "/v10/auth", "/client/v1/x"):
        assert without_version(path) == path
