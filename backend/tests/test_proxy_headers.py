"""The per-IP limits see the real client behind trusted proxies (SCRUM-541)."""

import json
import shlex
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.auth.guest_abuse import GuestAbuseLimiter, get_guest_abuse_limiter
from app.core.client_ip import TrustedProxyMiddleware
from app.core.config import Settings
from app.db.session import get_db
from app.guest.router import get_captcha_verifier
from app.main import app

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"
PROXY = "10.0.0.7"  # what the app's connection comes from
CLIENT = "203.0.113.1"  # what the proxy saw and appended
FORGED = "1.1.1.1"  # what the client sent itself


def _seen_ip(hops: int, *headers: str) -> str:
    """request.client.host for a request with these X-Forwarded-For headers."""
    probe = FastAPI()
    probe.add_middleware(TrustedProxyMiddleware, hops=hops)

    @probe.get("/ip")
    def ip(request: Request) -> str:
        return request.client.host

    client = TestClient(probe, client=(PROXY, 50000))
    return client.get("/ip", headers=[("X-Forwarded-For", h) for h in headers]).json()


@pytest.mark.parametrize(
    "headers",
    [
        (f"{FORGED}, {CLIENT}",),
        (f"{FORGED}, 2.2.2.2, 3.3.3.3, {CLIENT}",),
        (FORGED, CLIENT),  # the proxy added its own header line
        (f"not-an-ip,, {CLIENT}",),
    ],
)
def test_a_forged_entry_is_never_the_client(headers: tuple[str, ...]) -> None:
    assert _seen_ip(1, *headers) == CLIENT


def test_the_nth_entry_from_the_right_is_used() -> None:
    header = f"{FORGED}, {CLIENT}, 10.0.0.9"
    assert _seen_ip(2, header) == CLIENT
    assert _seen_ip(1, header) == "10.0.0.9"


@pytest.mark.parametrize("header", [CLIENT, f"{FORGED}, {CLIENT}"])
def test_the_header_is_ignored_by_default(header: str) -> None:
    assert Settings.model_fields["trusted_proxy_hops"].default == 0
    assert _seen_ip(0, header) == PROXY


@pytest.mark.parametrize(
    ("hops", "headers"),
    [
        (1, ()),
        (1, ("",)),
        (1, (f"{CLIENT}, unknown",)),
        (2, (FORGED,)),  # fewer entries than proxies: not the leftmost instead
    ],
)
def test_without_a_usable_entry_the_connection_address_stays(
    hops: int, headers: tuple[str, ...]
) -> None:
    assert _seen_ip(hops, *headers) == PROXY


def test_ipv6_addresses_have_one_spelling() -> None:
    assert _seen_ip(1, "2001:DB8:0:0::1") == "2001:db8::1"


@pytest.mark.parametrize("hops", ["-1", "11", "*"])
def test_the_setting_rejects_bad_values(monkeypatch, hops: str) -> None:
    monkeypatch.setenv("TRUSTED_PROXY_HOPS", hops)
    with pytest.raises(ValidationError, match="trusted_proxy_hops"):
        Settings(_env_file=None)


def test_the_app_uses_the_middleware_outermost() -> None:
    assert app.user_middleware[0].cls is TrustedProxyMiddleware


@pytest.fixture
def start_sessions():
    """Start one guest session per X-Forwarded-For value, all arriving from
    PROXY, with a limit of one session per IP. Returns the status codes."""
    limiter = GuestAbuseLimiter(session_ip_limit=1, session_device_limit=5)
    app.dependency_overrides[get_guest_abuse_limiter] = lambda: limiter
    app.dependency_overrides[get_captcha_verifier] = lambda: None
    app.dependency_overrides[get_db] = lambda: Mock()

    def start(hops: int, forwarded: list[str]) -> list[int]:
        served = TrustedProxyMiddleware(app, hops=hops)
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


def test_each_client_has_its_own_limit_behind_the_proxy(start_sessions) -> None:
    codes = start_sessions(1, [CLIENT, "203.0.113.2", CLIENT])
    assert codes == [201, 201, 429]


def test_a_forged_header_does_not_escape_the_limit(start_sessions) -> None:
    codes = start_sessions(1, [f"1.1.1.1, {CLIENT}", f"2.2.2.2, {CLIENT}"])
    assert codes == [201, 429]


def test_the_limits_ignore_the_header_by_default(start_sessions) -> None:
    codes = start_sessions(0, [CLIENT, "203.0.113.2"])
    assert codes == [201, 429]  # both counted as PROXY


def test_the_image_turns_off_uvicorns_own_proxy_headers() -> None:
    [line] = [
        line
        for line in DOCKERFILE.read_text(encoding="utf-8").splitlines()
        if line.startswith("CMD ")
    ]
    # sh -c "<migrate>; exec uvicorn ..." (SCRUM-599): the server is the last part.
    shell, flag, script = json.loads(line.removeprefix("CMD "))
    assert (shell, flag) == ("sh", "-c")
    command = shlex.split(script.rpartition("exec ")[2])
    assert command[:2] == ["uvicorn", "app.main:app"]
    assert "--no-proxy-headers" in command
    assert not any("forwarded-allow-ips" in part for part in command)
