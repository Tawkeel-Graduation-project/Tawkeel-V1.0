"""Email verification and password reset against PostgreSQL (SCRUM-562).

Uses the fake sender from conftest (``email_outbox``): nothing is sent.
"""

import logging
import os
import re
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from services.legal.registry import CURRENT
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import Session

from app.auth.account_email import EmailRateLimiter, get_email_rate_limiter
from app.auth.ai_rate_limit import AIRateLimiter
from app.auth.email_tokens import (
    RESET_PASSWORD,
    VERIFY_EMAIL,
    hash_token,
    issue_token,
    utc_now,
)
from app.auth.rate_limit import InMemoryRateLimiter, get_login_rate_limiter
from app.auth.security import hash_password
from app.db.models import EmailToken, User
from app.db.session import get_db
from app.main import app

test_db_url = os.environ.get("TEST_DATABASE_URL")
if not test_db_url:
    if os.environ.get("CI"):
        pytest.fail("TEST_DATABASE_URL is required in CI but was not set.")
    pytest.skip(
        "TEST_DATABASE_URL is not set; skipping database integration tests.",
        allow_module_level=True,
    )

PASSWORD = "OldPassword123!"
NEW_PASSWORD = "NewPassword456!"
CONSENT = {
    "accept_terms": True,
    "accept_privacy": True,
    "terms_version": CURRENT["terms"],
    "privacy_version": CURRENT["privacy"],
}
TOKEN_IN_LINK = re.compile(r"token=([A-Za-z0-9_\-%]+)")


@pytest.fixture(scope="module")
def engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    if "email_tokens" not in inspect(engine).get_table_names():
        pytest.fail("email_tokens does not exist; run alembic upgrade head")
    yield engine
    engine.dispose()


@pytest.fixture
def db(engine):
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
    )
    yield session
    session.close()
    transaction.rollback()
    connection.close()


@pytest.fixture
def client(db):
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_login_rate_limiter] = lambda: InMemoryRateLimiter()
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_login_rate_limiter, None)


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@example.com"


def _user(db: Session, *, verified: bool = False, **fields) -> User:
    user = User(
        email=fields.pop("email", _email()),
        full_name="مستخدم تجريبي",
        role=fields.pop("role", "client"),
        password_hash=hash_password(PASSWORD),
        email_verified_at=utc_now() if verified else None,
        **fields,
    )
    db.add(user)
    db.commit()
    return user


def _token_from(outbox, address: str) -> str:
    messages = outbox.to(address)
    assert messages, f"no email to {address}"
    match = TOKEN_IN_LINK.search(messages[-1].text)
    assert match
    return match.group(1)


def _login(client: TestClient, email: str, password: str):
    return client.post("/auth/login", json={"email": email, "password": password})


# --- email verification -----


def test_register_emails_a_link_that_verifies_the_account(
    client, db, email_outbox
) -> None:
    email = _email()
    resp = client.post(
        "/auth/register",
        json={
            "email": email,
            "password": PASSWORD,
            "full_name": "منى",
            "role": "client",
            **CONSENT,
        },
    )
    assert resp.status_code == 201
    assert resp.json()["email_verified"] is False
    assert "email_verified_at" not in resp.json()

    [message] = email_outbox.to(email)
    assert "/verify-email?token=" in message.text
    token = _token_from(email_outbox, email)

    assert client.post("/auth/verify-email", json={"token": token}).status_code == 200
    access = _login(client, email, PASSWORD).json()["access_token"]
    me = client.get("/auth/me", headers={"Authorization": f"Bearer {access}"})
    assert me.json()["email_verified"] is True


def test_valid_verification_token_succeeds(client, db) -> None:
    user = _user(db)
    raw = issue_token(db, user, VERIFY_EMAIL, timedelta(hours=24))
    db.commit()

    resp = client.post("/auth/verify-email", json={"token": raw})

    assert resp.status_code == 200
    assert resp.json()["message_ar"]
    db.refresh(user)
    assert user.email_verified_at is not None


def test_expired_verification_token_is_rejected(client, db) -> None:
    user = _user(db)
    raw = issue_token(
        db, user, VERIFY_EMAIL, timedelta(hours=24), now=utc_now() - timedelta(hours=25)
    )
    db.commit()

    resp = client.post("/auth/verify-email", json={"token": raw})

    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "invalid_or_expired_token"
    db.refresh(user)
    assert user.email_verified_at is None


def test_reused_verification_token_is_rejected(client, db) -> None:
    user = _user(db)
    raw = issue_token(db, user, VERIFY_EMAIL, timedelta(hours=24))
    db.commit()

    assert client.post("/auth/verify-email", json={"token": raw}).status_code == 200
    again = client.post("/auth/verify-email", json={"token": raw})
    assert again.status_code == 400
    assert again.json()["detail"]["code"] == "invalid_or_expired_token"


@pytest.mark.parametrize(
    "token", ["not-a-real-token", "x" * 43, "a" * 300, "token with spaces"]
)
def test_wrong_verification_token_is_rejected(client, db, token) -> None:
    user = _user(db)
    issue_token(db, user, VERIFY_EMAIL, timedelta(hours=24))
    db.commit()

    resp = client.post("/auth/verify-email", json={"token": token})

    assert resp.status_code == 400
    db.refresh(user)
    assert user.email_verified_at is None


def test_reset_token_cannot_verify_an_email(client, db) -> None:
    user = _user(db)
    raw = issue_token(db, user, RESET_PASSWORD, timedelta(minutes=30))
    db.commit()
    assert client.post("/auth/verify-email", json={"token": raw}).status_code == 400


def test_only_a_hash_of_the_token_is_stored(client, db, email_outbox) -> None:
    user = _user(db)
    client.post("/auth/forgot-password", json={"email": user.email})
    raw = _token_from(email_outbox, user.email)

    [row] = db.scalars(select(EmailToken).where(EmailToken.user_id == user.id))
    assert row.token_hash == hash_token(raw)
    assert raw not in row.token_hash
    dump = db.execute(
        text("SELECT CAST(t AS text) FROM email_tokens t WHERE user_id = :u"),
        {"u": user.id},
    ).scalar_one()
    assert raw not in dump


def test_resend_verification_replaces_the_old_link(client, db, email_outbox) -> None:
    user = _user(db)
    old = issue_token(db, user, VERIFY_EMAIL, timedelta(hours=24))
    db.commit()

    resp = client.post("/auth/resend-verification", json={"email": user.email})

    assert resp.status_code == 202
    new = _token_from(email_outbox, user.email)
    assert client.post("/auth/verify-email", json={"token": old}).status_code == 400
    assert client.post("/auth/verify-email", json={"token": new}).status_code == 200


def test_resend_verification_answers_the_same_for_everyone(
    client, db, email_outbox
) -> None:
    unverified = _user(db)
    verified = _user(db, verified=True)
    deleted = _user(db, deleted_at=utc_now().replace(tzinfo=None))
    unknown = _email()

    answers = [
        client.post("/auth/resend-verification", json={"email": address})
        for address in (unverified.email, verified.email, deleted.email, unknown)
    ]

    assert {resp.status_code for resp in answers} == {202}
    assert len({resp.text for resp in answers}) == 1
    assert [m.to for m in email_outbox.sent] == [unverified.email]


# --- password reset -----


def test_forgot_password_answers_the_same_for_known_and_unknown_emails(
    client, db, email_outbox
) -> None:
    user = _user(db)

    known = client.post("/auth/forgot-password", json={"email": user.email})
    unknown = client.post("/auth/forgot-password", json={"email": _email()})

    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    assert known.headers.get("content-length") == unknown.headers.get("content-length")
    assert [m.to for m in email_outbox.sent] == [user.email]
    assert "/reset-password?token=" in email_outbox.sent[0].text


def test_forgot_password_normalizes_the_email(client, db, email_outbox) -> None:
    user = _user(db)
    resp = client.post(
        "/auth/forgot-password", json={"email": f"  {user.email.upper()} "}
    )
    assert resp.status_code == 202
    assert email_outbox.to(user.email)


def test_reset_changes_the_password_and_the_old_one_stops_working(
    client, db, email_outbox
) -> None:
    user = _user(db)
    client.post("/auth/forgot-password", json={"email": user.email})
    token = _token_from(email_outbox, user.email)

    resp = client.post(
        "/auth/reset-password", json={"token": token, "new_password": NEW_PASSWORD}
    )

    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "no-store"
    assert _login(client, user.email, PASSWORD).status_code == 401
    assert _login(client, user.email, NEW_PASSWORD).status_code == 200


def test_reset_signs_out_existing_sessions(client, db, email_outbox) -> None:
    user = _user(db)
    old_access = _login(client, user.email, PASSWORD).json()["access_token"]
    headers = {"Authorization": f"Bearer {old_access}"}
    assert client.get("/auth/me", headers=headers).status_code == 200

    client.post("/auth/forgot-password", json={"email": user.email})
    token = _token_from(email_outbox, user.email)
    client.post(
        "/auth/reset-password", json={"token": token, "new_password": NEW_PASSWORD}
    )

    assert client.get("/auth/me", headers=headers).status_code == 401
    new_access = _login(client, user.email, NEW_PASSWORD).json()["access_token"]
    me = client.get("/auth/me", headers={"Authorization": f"Bearer {new_access}"})
    assert me.status_code == 200
    # The link proved the user owns the address.
    assert me.json()["email_verified"] is True


def test_expired_reset_token_is_rejected(client, db) -> None:
    user = _user(db)
    raw = issue_token(
        db,
        user,
        RESET_PASSWORD,
        timedelta(minutes=30),
        now=utc_now() - timedelta(minutes=31),
    )
    db.commit()

    resp = client.post(
        "/auth/reset-password", json={"token": raw, "new_password": NEW_PASSWORD}
    )

    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "invalid_or_expired_token"
    assert _login(client, user.email, PASSWORD).status_code == 200


def test_reused_reset_token_is_rejected(client, db) -> None:
    user = _user(db)
    raw = issue_token(db, user, RESET_PASSWORD, timedelta(minutes=30))
    db.commit()
    body = {"token": raw, "new_password": NEW_PASSWORD}

    assert client.post("/auth/reset-password", json=body).status_code == 200
    again = client.post(
        "/auth/reset-password", json={"token": raw, "new_password": "Another789!"}
    )
    assert again.status_code == 400
    assert _login(client, user.email, NEW_PASSWORD).status_code == 200


def test_wrong_reset_token_is_rejected(client, db) -> None:
    user = _user(db)
    issue_token(db, user, RESET_PASSWORD, timedelta(minutes=30))
    db.commit()

    resp = client.post(
        "/auth/reset-password",
        json={"token": "definitely-not-the-token", "new_password": NEW_PASSWORD},
    )

    assert resp.status_code == 400
    assert _login(client, user.email, PASSWORD).status_code == 200


def test_a_new_reset_request_invalidates_the_earlier_link(
    client, db, email_outbox
) -> None:
    user = _user(db)
    client.post("/auth/forgot-password", json={"email": user.email})
    first = _token_from(email_outbox, user.email)
    client.post("/auth/forgot-password", json={"email": user.email})
    second = _token_from(email_outbox, user.email)
    assert first != second

    stale = client.post(
        "/auth/reset-password", json={"token": first, "new_password": NEW_PASSWORD}
    )
    fresh = client.post(
        "/auth/reset-password", json={"token": second, "new_password": NEW_PASSWORD}
    )
    assert stale.status_code == 400
    assert fresh.status_code == 200


def test_verification_token_cannot_reset_a_password(client, db) -> None:
    user = _user(db)
    raw = issue_token(db, user, VERIFY_EMAIL, timedelta(hours=24))
    db.commit()
    resp = client.post(
        "/auth/reset-password", json={"token": raw, "new_password": NEW_PASSWORD}
    )
    assert resp.status_code == 400


def test_deleted_account_gets_no_reset_email_and_its_tokens_fail(
    client, db, email_outbox
) -> None:
    user = _user(db)
    raw = issue_token(db, user, RESET_PASSWORD, timedelta(minutes=30))
    user.deleted_at = utc_now().replace(tzinfo=None)
    db.commit()

    assert (
        client.post("/auth/forgot-password", json={"email": user.email}).status_code
        == 202
    )
    assert email_outbox.sent == []
    resp = client.post(
        "/auth/reset-password", json={"token": raw, "new_password": NEW_PASSWORD}
    )
    assert resp.status_code == 400


def test_short_new_password_is_rejected_without_echoing_it(client, db) -> None:
    user = _user(db)
    raw = issue_token(db, user, RESET_PASSWORD, timedelta(minutes=30))
    db.commit()
    resp = client.post(
        "/auth/reset-password", json={"token": raw, "new_password": "short"}
    )
    assert resp.status_code == 422
    assert raw not in resp.text
    assert '"short"' not in resp.text


def test_tokens_never_reach_the_logs(client, db, email_outbox, caplog) -> None:
    user = _user(db)
    with caplog.at_level(logging.DEBUG):
        client.post("/auth/forgot-password", json={"email": user.email})
        raw = _token_from(email_outbox, user.email)
        client.post(
            "/auth/reset-password", json={"token": raw, "new_password": NEW_PASSWORD}
        )
        client.post(
            "/auth/reset-password", json={"token": raw, "new_password": NEW_PASSWORD}
        )
    assert raw not in caplog.text


# --- rate limiting -----


def test_email_endpoints_are_rate_limited_the_same_for_unknown_emails(
    client, db, email_outbox
) -> None:
    limiter = EmailRateLimiter(
        per_email=AIRateLimiter(max_requests=2, window_seconds=3600),
        per_ip=AIRateLimiter(max_requests=100, window_seconds=3600),
    )
    app.dependency_overrides[get_email_rate_limiter] = lambda: limiter
    try:
        user = _user(db)
        for address in (user.email, _email()):
            codes = [
                client.post("/auth/forgot-password", json={"email": address})
                for _ in range(3)
            ]
            assert [r.status_code for r in codes] == [202, 202, 429]
            assert codes[2].json()["detail"]["code"] == "rate_limited"
            assert int(codes[2].headers["Retry-After"]) > 0
    finally:
        app.dependency_overrides.pop(get_email_rate_limiter, None)
    assert len(email_outbox.to(user.email)) == 2


# --- demo data -----


def test_seed_creates_the_demo_accounts_verified(db) -> None:
    from scripts.seed import USERS, seed

    seed(db)
    for data in USERS:
        user = db.scalar(select(User).where(User.email == data["email"]))
        assert user.email_verified_at is not None, data["email"]
