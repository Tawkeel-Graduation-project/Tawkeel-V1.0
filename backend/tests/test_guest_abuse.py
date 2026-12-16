"""Tests for guest abuse protection & CAPTCHA verification (SCRUM-491, 555)."""

from __future__ import annotations

import io
import json
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from services.security.captcha import (
    CaptchaResult,
    CaptchaVerificationError,
    TurnstileVerifier,
)

from app.auth.guest_abuse import GuestAbuseLimiter, get_guest_abuse_limiter
from app.db.session import get_db
from app.guest.dependencies import enforce_guest_ai_rate_limit
from app.guest.router import get_captcha_verifier
from app.main import app


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_turnstile_verifier_validates_server_side() -> None:
    verifier = TurnstileVerifier(
        secret_key="turnstile-secret",
        expected_hostname="tawkeel.example",
    )

    ok_body = json.dumps({"success": True, "hostname": "tawkeel.example"}).encode()
    with patch("urllib.request.urlopen", return_value=_FakeResponse(ok_body)):
        res = verifier.verify("valid-token", remote_ip="1.2.3.4")
    assert res == CaptchaResult(success=True, hostname="tawkeel.example")

    bad_body = json.dumps({"success": False}).encode()
    with patch("urllib.request.urlopen", return_value=_FakeResponse(bad_body)):
        with pytest.raises(CaptchaVerificationError):
            verifier.verify("bad-token")

    wrong_host = json.dumps({"success": True, "hostname": "evil.example"}).encode()
    with patch("urllib.request.urlopen", return_value=_FakeResponse(wrong_host)):
        with pytest.raises(CaptchaVerificationError, match="hostname"):
            verifier.verify("token")

    with pytest.raises(CaptchaVerificationError, match="required"):
        verifier.verify("")


def test_guest_abuse_limiter_blocks_ip_and_device_bursts() -> None:
    now = [100.0]
    limiter = GuestAbuseLimiter(
        session_ip_limit=3,
        session_device_limit=2,
        ai_ip_limit=4,
        ai_device_limit=3,
        window_seconds=60,
        clock=lambda: now[0],
    )

    # 2 sessions on same device succeed; 3rd from same device is blocked.
    assert limiter.check_session_start(ip="10.0.0.1", device_id="dev-11111111") is None
    assert limiter.check_session_start(ip="10.0.0.2", device_id="dev-11111111") is None
    retry = limiter.check_session_start(ip="10.0.0.3", device_id="dev-11111111")
    assert retry is not None and retry >= 1

    # 3 sessions from same IP (rotating devices) succeed; 4th is blocked.
    assert limiter.check_session_start(ip="10.0.0.9", device_id="dev-a1111111") is None
    assert limiter.check_session_start(ip="10.0.0.9", device_id="dev-b1111111") is None
    assert limiter.check_session_start(ip="10.0.0.9", device_id="dev-c1111111") is None
    assert (
        limiter.check_session_start(ip="10.0.0.9", device_id="dev-d1111111") is not None
    )

    # Window expiry resets limits.
    now[0] += 61.0
    assert limiter.check_session_start(ip="10.0.0.9", device_id="dev-d1111111") is None


def test_guest_session_endpoint_blocks_bad_captcha_and_rate_limits() -> None:
    class _FakeVerifier:
        def verify(self, token: str, *, remote_ip: str | None = None) -> CaptchaResult:
            if token != "good-turnstile-token":
                raise CaptchaVerificationError("CAPTCHA challenge was not passed")
            return CaptchaResult(success=True)

    limiter = GuestAbuseLimiter(session_ip_limit=2, session_device_limit=2)
    app.dependency_overrides[get_guest_abuse_limiter] = lambda: limiter
    app.dependency_overrides[get_captcha_verifier] = lambda: _FakeVerifier()
    # SCRUM-538: a started session is stored; no database in this unit test.
    app.dependency_overrides[get_db] = lambda: Mock()
    try:
        client = TestClient(app)

        bad = client.post(
            "/guest/session",
            json={"device_id": "device-12345678", "captcha_token": "bot-token"},
        )
        assert bad.status_code == 403
        assert bad.json()["detail"]["code"] == "captcha_failed"
        assert "message_ar" in bad.json()["detail"]

        ok = client.post(
            "/guest/session",
            json={
                "device_id": "device-12345678",
                "captcha_token": "good-turnstile-token",
            },
        )
        assert ok.status_code == 201
        data = ok.json()
        assert data["guest_token"]
        assert data["expires_in"] > 0

        # 3rd attempt hits device limit (2) and returns structured 429 + Retry-After.
        limited = client.post(
            "/guest/session",
            json={
                "device_id": "device-12345678",
                "captcha_token": "good-turnstile-token",
            },
        )
        assert limited.status_code == 429
        assert limited.json()["detail"]["code"] == "rate_limited"
        assert "message_ar" in limited.json()["detail"]
        assert limited.json()["detail"]["retryable"] is True
        assert "Retry-After" in limited.headers
    finally:
        app.dependency_overrides.clear()


def test_guest_ai_rate_limit_enforces_structured_429() -> None:
    """SCRUM-538: the limit is keyed by the session's device hash (the guest
    token itself is checked by get_guest_session, see test_guest_sessions)."""
    from types import SimpleNamespace

    from fastapi import HTTPException

    session = SimpleNamespace(device_hash="d" * 64)
    req = SimpleNamespace(client=SimpleNamespace(host="10.0.0.5"))
    limiter = GuestAbuseLimiter(ai_ip_limit=1, ai_device_limit=5)

    assert enforce_guest_ai_rate_limit(req, session=session, limiter=limiter) is session

    with pytest.raises(HTTPException) as exc:
        enforce_guest_ai_rate_limit(req, session=session, limiter=limiter)
    assert exc.value.status_code == 429
    assert exc.value.detail["code"] == "rate_limited"
    assert "message_ar" in exc.value.detail
    assert exc.value.detail["retryable"] is True
