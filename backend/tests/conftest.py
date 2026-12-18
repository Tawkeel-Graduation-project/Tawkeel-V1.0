"""Shared test environment setup."""

import os

import pytest

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://test_user:test_password@localhost/test_database",
)
os.environ.setdefault(
    "JWT_SECRET_KEY",
    "test_jwt_secret_key_at_least_32_characters_long_for_testing",
)
os.environ.setdefault(
    "REDACTION_ENCRYPTION_KEY",
    "test_redaction_encryption_key_at_least_32_chars_separate",
)
os.environ.setdefault(
    "REDACTION_HMAC_KEY",
    "test_redaction_hmac_key_at_least_32_characters_separate",
)
os.environ.setdefault(
    "VERIFICATION_ENCRYPTION_KEY",
    "test_verification_encryption_key_at_least_32_chars_sep",
)


@pytest.fixture(autouse=True)
def _reset_ai_rate_limiter():
    from app.auth.ai_rate_limit import get_ai_rate_limiter
    from app.auth.guest_abuse import get_guest_abuse_limiter
    from app.auth.security import clear_revoked_tokens
    from app.lawyer.router import get_upload_rate_limiter
    from app.notifications.router import (
        get_count_rate_limiter,
        get_notifications_rate_limiter,
    )

    caches = (
        get_ai_rate_limiter,
        get_guest_abuse_limiter,
        get_count_rate_limiter,
        get_notifications_rate_limiter,
        get_upload_rate_limiter,
    )
    for cache in caches:
        cache.cache_clear()
    clear_revoked_tokens()
    yield
    for cache in caches:
        cache.cache_clear()
    clear_revoked_tokens()


@pytest.fixture(autouse=True)
def _consent_given(monkeypatch):
    """SCRUM-558: every client/lawyer route needs the current terms and privacy
    consents. Tests written before that (Mock DBs, users made without
    consents) are about something else, so by default the check passes.
    Consent tests put the real check back:
    ``monkeypatch.setattr("app.legal.dependencies.missing_account_consents",
    missing_account_consents)``.
    """
    monkeypatch.setattr(
        "app.legal.dependencies.missing_account_consents", lambda _db, _uid: []
    )


@pytest.fixture(autouse=True)
def usage_meter(monkeypatch):
    """SCRUM-484: every provider made by the factory is metered. Tests get an
    in-memory ledger with no budget (app startup is pointed at it too, so
    nothing writes to a real database); budget tests configure their own."""
    from services.llm import usage
    from usage_fakes import InMemoryLedger

    import app.main
    from app.llm import metering

    meter = usage.Meter(InMemoryLedger())
    usage.configure_meter(meter)

    def build(settings):
        # Prices and budget from the test's settings, the in-memory ledger.
        configured = metering.build_meter(settings)
        meter.prices = configured.prices
        meter.monthly_budget_micros = configured.monthly_budget_micros
        meter.user_daily_token_limit = configured.user_daily_token_limit
        meter.webhook_url = None  # never post from tests
        return meter

    monkeypatch.setattr(app.main, "build_meter", build)
    yield meter
    usage.configure_meter(None)
