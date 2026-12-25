"""Account settings against PostgreSQL (SCRUM-565): GET/PATCH /me/account,
POST /me/password with real tokens (no get_current_user override, so token
revocation is tested end to end), delete-my-data and the migration.

Runs in a rolled-back transaction.
"""

import os
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from services.legal.consent import record_consent
from services.legal.registry import ACCOUNT_DOCS, CURRENT
from services.security.deletion import delete_user_personal_data
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.rate_limit import get_login_rate_limiter
from app.auth.security import create_access_token, hash_password
from app.db.models import AuditEvent, LawyerProfile, User
from app.db.session import get_db
from app.main import app

test_db_url = os.environ.get("TEST_DATABASE_URL")
if not test_db_url:
    if os.environ.get("CI"):
        pytest.fail(
            "TEST_DATABASE_URL is required in CI but was not set.", pytrace=False
        )
    pytest.skip(
        "TEST_DATABASE_URL is not set; skipping database integration tests.",
        allow_module_level=True,
    )

PASSWORD = "old-password-1"
NEW_PASSWORD = "new-password-2"
MIGRATION = next(
    (Path(__file__).parents[1] / "alembic" / "versions").glob("b7d2f5a9c318_*.py")
)


@pytest.fixture(scope="module")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    if "phone" not in {c["name"] for c in inspect(engine).get_columns("users")}:
        pytest.fail("users.phone missing; run alembic upgrade head", pytrace=False)
    yield engine
    engine.dispose()


@pytest.fixture
def db(test_engine):
    connection = test_engine.connect()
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
    def session():
        try:
            yield db
        except Exception:
            db.rollback()
            raise

    app.dependency_overrides[get_db] = session
    get_login_rate_limiter.cache_clear()
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()
        get_login_rate_limiter.cache_clear()


def _account(db: Session, role: str = "client", name: str = "سارة أحمد") -> User:
    user = User(
        role=role,
        email=f"{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password(PASSWORD),
        full_name=name,
    )
    db.add(user)
    db.flush()
    for doc in ACCOUNT_DOCS:
        record_consent(db, user.id, doc, CURRENT[doc])
    if role == "lawyer":
        db.add(LawyerProfile(user_id=user.id))
    db.commit()
    return user


def _login(client, user: User, password: str = PASSWORD):
    return client.post("/auth/login", json={"email": user.email, "password": password})


def _auth(client, user: User) -> dict[str, str]:
    resp = _login(client, user)
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _events(db: Session, user: User, action: str) -> list[AuditEvent]:
    db.expire_all()
    return list(
        db.scalars(
            select(AuditEvent).where(
                AuditEvent.actor_id == user.id, AuditEvent.action == action
            )
        )
    )


# --- GET / PATCH /me/account ---------------------------------------------------------


@pytest.mark.parametrize("role", ["client", "lawyer", "admin"])
def test_every_role_reads_its_own_account(client, db, role) -> None:
    user = _account(db, role=role)
    resp = client.get("/me/account", headers=_auth(client, user))
    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "id": str(user.id),
        "email": user.email,
        "full_name": "سارة أحمد",
        "phone": None,
        "role": role,
        "created_at": body["created_at"],
        "consents_url": "/me/consents",
        "delete_data_url": "/me/delete-data",
    }
    assert body["created_at"].endswith("Z")


def test_patch_changes_only_what_was_sent(client, db) -> None:
    user = _account(db)
    headers = _auth(client, user)

    resp = client.patch("/me/account", json={"phone": "٠١٠ ١٢٣٤-٥٦٧٨"}, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["phone"] == "+201012345678"
    assert resp.json()["full_name"] == "سارة أحمد"

    resp = client.patch(
        "/me/account", json={"full_name": "  سارة محمود  "}, headers=headers
    )
    assert (resp.json()["full_name"], resp.json()["phone"]) == (
        "سارة محمود",
        "+201012345678",
    )
    assert client.get("/me/account", headers=headers).json() == resp.json()

    for cleared in (None, ""):
        resp = client.patch("/me/account", json={"phone": cleared}, headers=headers)
        assert resp.json()["phone"] is None

    events = _events(db, user, "account.updated")
    assert [e.after for e in events] == [
        {"changed_fields": ["phone"]},
        {"changed_fields": ["full_name"]},
        {"changed_fields": ["phone"]},  # the second clear changed nothing
    ]
    assert "+20" not in str([e.after for e in events])


def test_patch_rejects_bad_input_without_writing(client, db) -> None:
    user = _account(db)
    headers = _auth(client, user)
    for body in (
        {"phone": "0131234567"},
        {"full_name": "س"},
        {"email": "new@example.com"},  # changing the email waits for PR #552
        {"role": "admin"},
    ):
        resp = client.patch("/me/account", json=body, headers=headers)
        assert resp.status_code == 422, body
        assert "0131234567" not in resp.text  # values are never echoed
    assert _events(db, user, "account.updated") == []


def test_the_database_only_stores_normalized_phones(db) -> None:
    user = _account(db)
    with pytest.raises(IntegrityError), db.begin_nested():
        db.execute(
            text("UPDATE users SET phone = '01012345678' WHERE id = :id"),
            {"id": user.id},
        )


@pytest.mark.parametrize(
    ("status", "allowed"),
    [
        ("not_submitted", True),
        ("rejected", True),
        ("pending", False),
        ("approved", False),
    ],
)
def test_a_lawyer_name_follows_the_verification_lock(
    client, db, status, allowed
) -> None:
    user = _account(db, role="lawyer", name="أ. منى")
    profile = db.scalar(select(LawyerProfile).where(LawyerProfile.user_id == user.id))
    profile.verification_status = status
    profile.verified = status == "approved"
    profile.rejection_reason_code = "mismatch_name" if status == "rejected" else None
    db.commit()
    headers = _auth(client, user)

    resp = client.patch(
        "/me/account", json={"full_name": "أ. منى أحمد"}, headers=headers
    )
    if allowed:
        assert resp.status_code == 200
        # One name: the lawyer's profile shows the new one too.
        assert client.get("/lawyer/profile", headers=headers).json()["full_name"] == (
            "أ. منى أحمد"
        )
    else:
        assert resp.status_code == 409
        assert resp.json()["detail"]["code"] == "verification_locked"
        assert resp.json()["detail"]["fields"] == ["full_name"]
        db.expire_all()
        assert db.get(User, user.id).full_name == "أ. منى"
    # The phone is never locked, and resending the current name isn't a change.
    current = db.get(User, user.id).full_name
    same = client.patch(
        "/me/account",
        json={"phone": "01112345678", "full_name": current},
        headers=headers,
    )
    assert same.status_code == 200
    assert _events(db, user, "account.updated")[-1].after == {
        "changed_fields": ["phone"]
    }


# --- POST /me/password ---------------------------------------------------------------


def test_changing_the_password_ends_every_older_token(client, db) -> None:
    user = _account(db)
    phone_tab, laptop = _auth(client, user), _auth(client, user)

    resp = client.post(
        "/me/password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=laptop,
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    body = resp.json()
    assert body["token_type"] == "bearer" and body["expires_in"] > 0
    fresh = {"Authorization": f"Bearer {body['access_token']}"}

    # Each request is new, as on another worker: only the DB decides.
    for old in (phone_tab, laptop):
        assert client.get("/me/account", headers=old).status_code == 401
    # A token minted in-process without the claim (as before SCRUM-565) is
    # refused as well.
    legacy = create_access_token(str(user.id))
    assert (
        client.get(
            "/me/account", headers={"Authorization": f"Bearer {legacy}"}
        ).status_code
        == 401
    )
    assert client.get("/me/account", headers=fresh).status_code == 200

    assert _login(client, user).status_code == 401
    relogin = _login(client, user, NEW_PASSWORD)
    assert relogin.status_code == 200
    again = {"Authorization": f"Bearer {relogin.json()['access_token']}"}
    assert client.get("/me/account", headers=again).status_code == 200

    [event] = _events(db, user, "account.password_changed")
    assert (event.before, event.after) == (None, None)


def test_wrong_current_password_is_403_then_rate_limited(client, db) -> None:
    user = _account(db)
    headers = _auth(client, user)
    wrong = {"current_password": "not-it", "new_password": NEW_PASSWORD}
    for _ in range(5):  # LOGIN_RATE_LIMIT_EMAIL_MAX_FAILURES
        resp = client.post("/me/password", json=wrong, headers=headers)
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "wrong_password"

    blocked = client.post("/me/password", json=wrong, headers=headers)
    assert blocked.status_code == 429
    assert blocked.json()["detail"]["code"] == "rate_limited"
    assert int(blocked.headers["retry-after"]) > 0
    # Shared with login: the same email is now blocked there too.
    assert _login(client, user).status_code == 429
    # Nothing changed: the token still works.
    assert client.get("/me/account", headers=headers).status_code == 200
    assert _events(db, user, "account.password_changed") == []


def test_the_new_password_must_be_strong_and_different(client, db) -> None:
    user = _account(db)
    headers = _auth(client, user)
    weak = client.post(
        "/me/password",
        json={"current_password": PASSWORD, "new_password": "short"},
        headers=headers,
    )
    assert weak.status_code == 422
    same = client.post(
        "/me/password",
        json={"current_password": PASSWORD, "new_password": PASSWORD},
        headers=headers,
    )
    assert same.status_code == 422
    assert same.json()["detail"]["code"] == "same_password"
    assert client.get("/me/account", headers=headers).status_code == 200


# --- deletion and the migration ------------------------------------------------------


def test_delete_my_data_clears_the_phone(client, db) -> None:
    user = _account(db)
    headers = _auth(client, user)
    client.patch("/me/account", json={"phone": "01512345678"}, headers=headers)

    delete_user_personal_data(db, user_id=user.id)
    db.commit()

    db.expire_all()
    assert db.get(User, user.id).phone is None


def _run(db: Session, step: str) -> None:
    db.flush()
    namespace: dict = {}
    exec(compile(MIGRATION.read_text(), str(MIGRATION), "exec"), namespace)
    with Operations.context(MigrationContext.configure(db.connection())):
        namespace[step]()
    db.expire_all()


def test_migration_down_and_up(db) -> None:
    user = _account(db)
    db.execute(
        text("UPDATE users SET phone = '+201012345678' WHERE id = :id"),
        {"id": user.id},
    )
    _run(db, "downgrade")
    columns = {c["name"] for c in inspect(db.connection()).get_columns("users")}
    assert not {"phone", "password_changed_at"} & columns
    _run(db, "upgrade")
    columns = {c["name"] for c in inspect(db.connection()).get_columns("users")}
    assert {"phone", "password_changed_at"} <= columns
    with pytest.raises(IntegrityError), db.begin_nested():
        db.execute(text("UPDATE users SET phone = 'x' WHERE id = :id"), {"id": user.id})
