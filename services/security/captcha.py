"""Server-side CAPTCHA verification (SCRUM-491, SCRUM-555)."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Protocol


class CaptchaVerificationError(PermissionError):
    """Raised when server-side CAPTCHA verification fails or cannot be verified."""


@dataclass(frozen=True)
class CaptchaResult:
    """Verified CAPTCHA outcome from the provider."""

    success: bool
    hostname: str | None = None
    action: str | None = None


class CaptchaVerifier(Protocol):
    """Protocol for server-side CAPTCHA verification."""

    def verify(self, token: str, *, remote_ip: str | None = None) -> CaptchaResult: ...


class TurnstileVerifier:
    """Cloudflare Turnstile server-side verifier (SCRUM-555)."""

    def __init__(
        self,
        *,
        secret_key: str,
        verify_url: str = "https://challenges.cloudflare.com/turnstile/v0/siteverify",
        expected_hostname: str | None = None,
        timeout: float = 5.0,
    ) -> None:
        if not secret_key or not secret_key.strip():
            raise ValueError("Turnstile secret_key must not be empty")
        self._secret_key = secret_key.strip()
        self._verify_url = verify_url
        self._expected_hostname = expected_hostname
        self._timeout = timeout

    def verify(self, token: str, *, remote_ip: str | None = None) -> CaptchaResult:
        if not token or not token.strip():
            raise CaptchaVerificationError("CAPTCHA token is required")

        form: dict[str, str] = {
            "secret": self._secret_key,
            "response": token.strip(),
        }
        if remote_ip:
            form["remoteip"] = remote_ip

        data = urllib.parse.urlencode(form).encode("utf-8")
        req = urllib.request.Request(
            self._verify_url,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
        ) as e:
            raise CaptchaVerificationError(
                "CAPTCHA provider verification failed"
            ) from e

        if not isinstance(body, dict) or not body.get("success"):
            raise CaptchaVerificationError("CAPTCHA challenge was not passed")

        hostname = body.get("hostname")
        if self._expected_hostname and hostname != self._expected_hostname:
            raise CaptchaVerificationError("CAPTCHA hostname mismatch")

        return CaptchaResult(
            success=True,
            hostname=hostname,
            action=body.get("action"),
        )
