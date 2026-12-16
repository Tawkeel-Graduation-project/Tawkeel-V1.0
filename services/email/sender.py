"""Email senders behind one small interface (SCRUM-562).

- ``ResendEmailSender`` posts to the Resend HTTP API (standard library only).
- ``ConsoleEmailSender`` logs the whole email instead of sending it, for local
  development. It is the only place a raw token or full link may be logged,
  which is why the settings refuse it when ``APP_ENV=production``.
- ``FakeEmailSender`` keeps the emails in a list, for tests.

Senders raise ``EmailDeliveryError`` with a message that never contains the
email body, the recipient or the API key.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass
from threading import Lock
from typing import Any, Protocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OutgoingEmail:
    """One plain-text email, with an optional HTML version."""

    to: str
    subject: str
    text: str
    html: str | None = None

    def __repr__(self) -> str:  # the body holds live tokens: keep it out of logs
        return f"OutgoingEmail(subject={self.subject!r})"


class EmailDeliveryError(Exception):
    """The provider did not accept the email. Safe to log."""


class EmailSender(Protocol):
    name: str

    def send(self, message: OutgoingEmail) -> None:
        """Deliver one email or raise ``EmailDeliveryError``."""


class ConsoleEmailSender:
    """Development only: log the email instead of sending it."""

    name = "console"

    def __init__(self, sender: str) -> None:
        self.sender = sender

    def send(self, message: OutgoingEmail) -> None:
        logger.info(
            "Email not sent (EMAIL_PROVIDER=console)\nFrom: %s\nTo: %s\n"
            "Subject: %s\n\n%s",
            self.sender,
            message.to,
            message.subject,
            message.text,
        )


class FakeEmailSender:
    """Tests: remember every email."""

    name = "fake"

    def __init__(self) -> None:
        self.sent: list[OutgoingEmail] = []
        self._lock = Lock()

    def send(self, message: OutgoingEmail) -> None:
        with self._lock:
            self.sent.append(message)

    def to(self, address: str) -> list[OutgoingEmail]:
        return [message for message in self.sent if message.to == address]


class ResendEmailSender:
    """Send through https://resend.com (POST /emails)."""

    name = "resend"

    def __init__(
        self,
        *,
        api_key: str,
        sender: str,
        api_base: str = "https://api.resend.com",
        timeout_seconds: float = 10.0,
        opener: Any = None,
    ) -> None:
        if not api_key:
            raise ValueError("Resend needs an API key")
        self._api_key = api_key
        self.sender = sender
        self._url = api_base.rstrip("/") + "/emails"
        self._timeout = timeout_seconds
        self._open = opener or urllib.request.urlopen

    def __repr__(self) -> str:
        return f"ResendEmailSender(sender={self.sender!r})"

    def send(self, message: OutgoingEmail) -> None:
        payload: dict[str, Any] = {
            "from": self.sender,
            "to": [message.to],
            "subject": message.subject,
            "text": message.text,
        }
        if message.html is not None:
            payload["html"] = message.html
        request = urllib.request.Request(
            self._url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "tawkeel-backend",
            },
        )
        try:
            with self._open(request, timeout=self._timeout) as response:
                status = getattr(response, "status", 200)
        except urllib.error.HTTPError as exc:
            # Only the status code: the response body may echo the request.
            raise EmailDeliveryError(f"Resend rejected the email: HTTP {exc.code}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise EmailDeliveryError(
                f"Resend could not be reached: {type(exc).__name__}"
            ) from None
        if not 200 <= status < 300:
            raise EmailDeliveryError(f"Resend rejected the email: HTTP {status}")


def build_email_sender(settings: Any) -> EmailSender:
    """The sender the settings ask for (validated in ``Settings``)."""
    if settings.email_provider == "resend":
        return ResendEmailSender(
            api_key=settings.resend_api_key.get_secret_value(),
            sender=settings.email_from,
            api_base=settings.resend_api_base,
            timeout_seconds=settings.resend_timeout_seconds,
        )
    return ConsoleEmailSender(settings.email_from)
