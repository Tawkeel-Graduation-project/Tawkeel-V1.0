"""Email senders, templates, token helpers and email settings (SCRUM-562)."""

import io
import json
import logging
import urllib.error

import pytest
from pydantic import ValidationError
from services.email import (
    ConsoleEmailSender,
    EmailDeliveryError,
    FakeEmailSender,
    OutgoingEmail,
    ResendEmailSender,
    build_email_sender,
)
from services.email.templates import password_reset_email, verification_email

from app.auth.account_email import EmailRateLimiter, _deliver
from app.auth.ai_rate_limit import AIRateLimiter
from app.auth.email_tokens import generate_token, hash_token
from app.core.config import Settings

API_KEY = "re_unit_test_key_not_real_0123456789"
LINK = "http://localhost:3000/reset-password?token=abc123"


def _settings(monkeypatch, **env: str) -> Settings:
    for key in ("APP_ENV", "EMAIL_PROVIDER", "RESEND_API_KEY", "FRONTEND_URL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None)


# --- settings -----


def test_console_is_the_default_outside_production(monkeypatch) -> None:
    settings = _settings(monkeypatch)
    assert settings.email_provider == "console"
    assert settings.email_from == "Tawkeel <onboarding@resend.dev>"
    assert isinstance(build_email_sender(settings), ConsoleEmailSender)


@pytest.mark.parametrize("app_env", ["production", " Production "])
def test_production_refuses_the_console_sender(monkeypatch, app_env) -> None:
    with pytest.raises(ValidationError, match="EMAIL_PROVIDER=console"):
        _settings(monkeypatch, APP_ENV=app_env, EMAIL_PROVIDER="console")


def test_production_with_resend_starts(monkeypatch) -> None:
    settings = _settings(
        monkeypatch,
        APP_ENV="production",
        EMAIL_PROVIDER="resend",
        RESEND_API_KEY=API_KEY,
        FRONTEND_URL="https://tawkeel.example",
    )
    sender = build_email_sender(settings)
    assert isinstance(sender, ResendEmailSender)
    assert API_KEY not in repr(sender)


def test_resend_needs_an_api_key(monkeypatch) -> None:
    with pytest.raises(ValidationError, match="RESEND_API_KEY is required"):
        _settings(monkeypatch, EMAIL_PROVIDER="resend")


def test_placeholder_resend_key_is_rejected(monkeypatch) -> None:
    with pytest.raises(ValidationError, match="placeholder"):
        _settings(
            monkeypatch, EMAIL_PROVIDER="resend", RESEND_API_KEY="replace_with_key"
        )


def test_unknown_provider_is_rejected(monkeypatch) -> None:
    with pytest.raises(ValidationError, match="EMAIL_PROVIDER"):
        _settings(monkeypatch, EMAIL_PROVIDER="carrier-pigeon")


def test_settings_errors_never_echo_the_api_key(monkeypatch) -> None:
    with pytest.raises(ValidationError) as error:
        _settings(
            monkeypatch,
            APP_ENV="production",
            EMAIL_PROVIDER="console",
            RESEND_API_KEY=API_KEY,
        )
    assert API_KEY not in str(error.value)


def test_frontend_url_loses_its_trailing_slash(monkeypatch) -> None:
    settings = _settings(monkeypatch, FRONTEND_URL="https://tawkeel.example/ ")
    assert settings.frontend_url == "https://tawkeel.example"


def test_frontend_url_must_be_http(monkeypatch) -> None:
    with pytest.raises(ValidationError, match="FRONTEND_URL"):
        _settings(monkeypatch, FRONTEND_URL="javascript:alert(1)")


@pytest.mark.parametrize(
    "url",
    [
        None,  # the default, http://localhost:3000
        "http://tawkeel.example",
        "https://localhost:3000",
        "https://LOCALHOST",
        "https://app.localhost",
        "https://127.0.0.1:3000",
        "https://[::1]:3000",
        "https://0.0.0.0",
        "https://:3000",
    ],
)
def test_production_refuses_a_local_or_plain_http_frontend_url(
    monkeypatch, url
) -> None:
    env = {"APP_ENV": "production", "EMAIL_PROVIDER": "resend"}
    if url is not None:
        env["FRONTEND_URL"] = url
    with pytest.raises(ValidationError, match="FRONTEND_URL must be an https URL"):
        _settings(monkeypatch, RESEND_API_KEY=API_KEY, **env)


def test_localhost_frontend_url_is_fine_in_development(monkeypatch) -> None:
    settings = _settings(monkeypatch, FRONTEND_URL="http://localhost:3000")
    assert settings.frontend_url == "http://localhost:3000"


# --- tokens -----


def test_tokens_are_random_and_hashed_with_sha256() -> None:
    tokens = {generate_token() for _ in range(50)}
    assert len(tokens) == 50
    token = tokens.pop()
    assert len(token) >= 43  # 32 random bytes
    digest = hash_token(token)
    assert len(digest) == 64 and token not in digest
    assert hash_token(token) == digest


# --- senders -----


def _message() -> OutgoingEmail:
    return OutgoingEmail(to="user@example.com", subject="s", text=LINK, html="<p>h</p>")


def test_console_sender_logs_instead_of_sending(caplog) -> None:
    with caplog.at_level(logging.INFO, logger="services.email.sender"):
        ConsoleEmailSender("Tawkeel <x@example.com>").send(_message())
    assert LINK in caplog.text


def test_message_repr_hides_the_body() -> None:
    assert LINK not in repr(_message())


class _Response(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_resend_sender_posts_the_email() -> None:
    seen = {}

    def opener(request, timeout):
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        seen["body"] = json.loads(request.data)
        seen["timeout"] = timeout
        return _Response(b'{"id": "1"}')

    sender = ResendEmailSender(
        api_key=API_KEY,
        sender="Tawkeel <onboarding@resend.dev>",
        timeout_seconds=5,
        opener=opener,
    )
    sender.send(_message())
    assert seen["url"] == "https://api.resend.com/emails"
    assert seen["auth"] == f"Bearer {API_KEY}"
    assert seen["timeout"] == 5
    assert seen["body"] == {
        "from": "Tawkeel <onboarding@resend.dev>",
        "to": ["user@example.com"],
        "subject": "s",
        "text": LINK,
        "html": "<p>h</p>",
    }


def test_resend_errors_hold_no_secret_body_or_recipient() -> None:
    def opener(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 422, "bad", {}, io.BytesIO(LINK.encode())
        )

    sender = ResendEmailSender(api_key=API_KEY, sender="a@b.example", opener=opener)
    with pytest.raises(EmailDeliveryError) as error:
        sender.send(_message())
    text = str(error.value)
    assert "422" in text
    for secret in (API_KEY, LINK, "user@example.com"):
        assert secret not in text


def test_resend_network_error_is_a_delivery_error() -> None:
    def opener(request, timeout):
        raise urllib.error.URLError("dns failure for " + LINK)

    sender = ResendEmailSender(api_key=API_KEY, sender="a@b.example", opener=opener)
    with pytest.raises(EmailDeliveryError) as error:
        sender.send(_message())
    assert LINK not in str(error.value)


def test_failed_delivery_is_logged_without_the_link(caplog) -> None:
    class Broken:
        name = "broken"

        def send(self, message):
            raise RuntimeError(f"boom {message.text}")

    with caplog.at_level(logging.WARNING):
        _deliver(Broken(), _message(), "reset_password")
    assert "RuntimeError" in caplog.text
    assert LINK not in caplog.text
    assert not any(record.exc_info for record in caplog.records)


def test_fake_sender_keeps_the_emails() -> None:
    outbox = FakeEmailSender()
    outbox.send(_message())
    assert outbox.to("user@example.com") == [_message()]


# --- templates -----


def test_verification_email_is_arabic_first_with_the_link() -> None:
    message = verification_email(
        to="u@example.com", full_name="منى", link=LINK, ttl_hours=24
    )
    assert message.subject.startswith("تأكيد")
    assert message.text.startswith("مرحباً منى")
    assert LINK in message.text and "24" in message.text
    assert 'dir="rtl"' in message.html


def test_reset_email_escapes_the_name_in_html() -> None:
    message = password_reset_email(
        to="u@example.com", full_name="<b>x</b>", link=LINK, ttl_minutes=30
    )
    assert "<b>x</b>" not in message.html
    assert "&lt;b&gt;" in message.html
    assert LINK.replace("&", "&amp;") in message.html
    assert "30" in message.text


# --- rate limiter -----


def test_email_rate_limiter_counts_per_email_and_per_ip() -> None:
    limiter = EmailRateLimiter(
        per_email=AIRateLimiter(max_requests=2, window_seconds=60),
        per_ip=AIRateLimiter(max_requests=3, window_seconds=60),
    )
    assert limiter.check(email="a@x.example", ip="1.1.1.1") is None
    assert limiter.check(email="a@x.example", ip="1.1.1.1") is None
    # Third request for this email, from another IP: the email limit applies.
    assert limiter.check(email="a@x.example", ip="2.2.2.2") is not None
    # A new email from the first IP: allowed once more, then the IP is full.
    assert limiter.check(email="b@x.example", ip="1.1.1.1") is None
    assert limiter.check(email="c@x.example", ip="1.1.1.1") is not None


def test_a_request_blocked_by_ip_does_not_count_against_the_email() -> None:
    limiter = EmailRateLimiter(
        per_email=AIRateLimiter(max_requests=1, window_seconds=60),
        per_ip=AIRateLimiter(max_requests=1, window_seconds=60),
    )
    assert limiter.check(email="a@x.example", ip="1.1.1.1") is None
    assert limiter.check(email="victim@x.example", ip="1.1.1.1") is not None
    assert limiter.check(email="victim@x.example", ip="2.2.2.2") is None


def test_token_attempts_have_their_own_ip_window() -> None:
    limiter = EmailRateLimiter(
        per_email=AIRateLimiter(max_requests=5, window_seconds=60),
        per_ip=AIRateLimiter(max_requests=1, window_seconds=60),
    )
    assert limiter.check(email="a@x.example", ip="1.1.1.1") is None
    assert limiter.check_token_attempt(ip="1.1.1.1") is None
    assert limiter.check_token_attempt(ip="1.1.1.1") is not None
    assert limiter.check_token_attempt(ip="2.2.2.2") is None
