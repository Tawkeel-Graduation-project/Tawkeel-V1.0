"""Shared test environment setup."""

import os

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://test_user:test_password@localhost/test_database",
)
os.environ.setdefault(
    "JWT_SECRET_KEY",
    "test_jwt_secret_key_at_least_32_characters_long_for_testing",
)


import pytest  # noqa: E402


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
