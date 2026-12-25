"""The per-IP limits see the real client behind a trusted proxy (SCRUM-541)."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.auth.guest_abuse import GuestAbuseLimiter, get_guest_abuse_limiter
from app.db.session import get_db
from app.guest.router import get_captcha_verifier
from app.main import app

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"
PROXY = "10.0.0.7"


@pytest.fixture
def start_sessions():
    """Start one guest session per X-Forwarded-For value, all arriving from
    PROXY, with a limit of one session per IP. Returns the status codes."""
    limiter = GuestAbuseLimiter(session_ip_limit=1, session_device_limit=5)
    app.dependency_overrides[get_guest_abuse_limiter] = lambda: limiter
    app.dependency_overrides[get_captcha_verifier] = lambda: None
    app.dependency_overrides[get_db] = lambda: Mock()

    def start(trusted: str, forwarded: list[str]) -> list[int]:
        # What uvicorn wraps the app in with --proxy-headers and
        # --forwarded-allow-ips <trusted>.
        served = ProxyHeadersMiddleware(app, trusted_hosts=trusted)
        client = TestClient(served, client=(PROXY, 50000))
        return [
            client.post(
                "/guest/session",
                headers={"X-Forwarded-For": value},
                json={"device_id": f"device-{i:08d}"},
            ).status_code
            for i, value in enumerate(forwarded)
        ]

    yield start
    for dependency in (get_guest_abuse_limiter, get_captcha_verifier, get_db):
        app.dependency_overrides.pop(dependency, None)


@pytest.mark.parametrize("trusted", [PROXY, "10.0.0.0/8", "*"])
def test_forwarded_ip_is_used_when_the_proxy_is_trusted(
    start_sessions, trusted: str
) -> None:
    # Two clients have their own buckets; the first one's second try is blocked.
    codes = start_sessions(trusted, ["203.0.113.1", "203.0.113.2", "203.0.113.1"])
    assert codes == [201, 201, 429]


def test_forwarded_ip_is_ignored_when_the_proxy_is_not_trusted(start_sessions) -> None:
    codes = start_sessions("127.0.0.1", ["203.0.113.1", "203.0.113.2"])
    assert codes == [201, 429]  # both counted as PROXY


def test_a_forged_entry_is_skipped_when_the_proxy_address_is_named(
    start_sessions,
) -> None:
    # nginx appends the address it saw, so the last untrusted entry is real.
    codes = start_sessions(PROXY, ["1.1.1.1, 203.0.113.1", "2.2.2.2, 203.0.113.1"])
    assert codes == [201, 429]


def test_the_image_starts_uvicorn_with_proxy_headers() -> None:
    [line] = [
        line
        for line in DOCKERFILE.read_text(encoding="utf-8").splitlines()
        if line.startswith("CMD ")
    ]
    shell, flag, command = json.loads(line.removeprefix("CMD "))
    assert (shell, flag) == ("sh", "-c")
    assert command.startswith("exec uvicorn app.main:app ")
    assert "--proxy-headers" in command
    # Quoted, so the shell does not expand "*"; loopback only by default.
    assert '--forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}"' in command
