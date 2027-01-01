"""Shared test environment setup."""

import os

import pytest

# Alembic prefers this one over DATABASE_URL, which is all the tests set: left in
# the shell, a test's downgrade would run on the developer's real database.
os.environ.pop("MIGRATION_DATABASE_URL", None)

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

# Never report test errors, even if the developer's .env has a DSN (SCRUM-601).
os.environ["SENTRY_DSN"] = ""


@pytest.fixture(autouse=True)
def _reset_ai_rate_limiter():
    from app.auth.ai_rate_limit import get_ai_rate_limiter
    from app.auth.guest_abuse import (
        get_claim_failure_limiter,
        get_guest_abuse_limiter,
    )
    from app.auth.refresh_tokens import (
        get_refresh_failure_limiter,
        get_refresh_family_limiter,
    )
    from app.auth.security import clear_revoked_tokens
    from app.lawyer.router import get_upload_rate_limiter
    from app.notifications.router import (
        get_count_rate_limiter,
        get_notifications_rate_limiter,
    )

    caches = (
        get_ai_rate_limiter,
        get_claim_failure_limiter,
        get_guest_abuse_limiter,
        get_count_rate_limiter,
        get_notifications_rate_limiter,
        get_refresh_failure_limiter,
        get_refresh_family_limiter,
        get_upload_rate_limiter,
    )
    for cache in caches:
        cache.cache_clear()
    clear_revoked_tokens()
    yield
    for cache in caches:
        cache.cache_clear()
    clear_revoked_tokens()


@pytest.fixture(autouse=True, scope="session")
def _no_readiness_timer():
    """SCRUM-444: the app checks its database and models every minute. No test
    app does; the readiness tests start the timer themselves, with stand-ins."""
    from contextlib import nullcontext

    import app.main

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(app.main, "keep_readiness_fresh", nullcontext)
        yield


@pytest.fixture(autouse=True)
def email_outbox():
    """SCRUM-562: no test sends or logs real email. Every app request uses a
    fake sender (returned here, so tests can read the emails) and a fresh
    email rate limiter."""
    from services.email import FakeEmailSender

    from app.auth.account_email import get_email_rate_limiter, get_email_sender
    from app.main import app

    outbox = FakeEmailSender()
    get_email_rate_limiter.cache_clear()
    app.dependency_overrides[get_email_sender] = lambda: outbox
    yield outbox
    app.dependency_overrides.pop(get_email_sender, None)
    get_email_rate_limiter.cache_clear()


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

    monkeypatch.setattr("app.core.preflight.build_meter", build)
    yield meter
    usage.configure_meter(None)
