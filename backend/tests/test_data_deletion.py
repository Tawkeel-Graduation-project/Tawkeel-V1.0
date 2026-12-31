"""Delete my data (SCRUM-560), no database: the coverage guard, the endpoint
contract, and tombstoned users' tokens.

The deletion itself runs against PostgreSQL in test_data_deletion_integration.py.
"""

import uuid
from datetime import datetime
from unittest.mock import Mock

import jwt
import pytest
from fastapi.testclient import TestClient
from services.security import deletion
from services.security.deletion import (
    ANONYMIZE,
    DELETE,
    KEEP,
    POLICY,
    DeletionResult,
    uncovered_tables,
    user_linked_tables,
)
from sqlalchemy import Column, ForeignKey, MetaData, String, Table, Uuid
from sqlalchemy.orm import Session

from app.account.router import get_verification_store
from app.auth.dependencies import get_current_user
from app.auth.rate_limit import InMemoryRateLimiter, get_login_rate_limiter
from app.auth.security import (
    create_access_token,
    decode_access_token,
    hash_password,
)
from app.db.base import Base
from app.db.models import User
from app.db.session import get_db
from app.main import app

PASSWORD = "correct horse battery staple"
URL = "/me/delete-data"
BODY = {"password": PASSWORD, "confirm": "DELETE"}

# --- coverage guard (SCRUM-561) -----


def test_every_user_linked_table_has_a_policy() -> None:
    """A new table linked to users must be added to deletion.POLICY first."""
    assert uncovered_tables(Base.metadata) == set()


def test_policy_names_real_tables_with_an_action_and_a_reason() -> None:
    assert POLICY.keys() <= Base.metadata.tables.keys()
    for table, (action, reason) in POLICY.items():
        assert action in (DELETE, ANONYMIZE, KEEP), table
        assert reason.strip(), table


def test_linked_tables_are_the_expected_ones() -> None:
    assert user_linked_tables(Base.metadata) == {
        "users",
        "lawyer_profiles",
        "availability_slots",
        "availability_blocks",
        "requests",
        "cases",
        "conversations",
        "messages",
        "documents",
        "meetings",
        "workflows",
        "audit_events",
        "consents",
        "notifications",
        "email_tokens",
        "refresh_tokens",
        "guest_sessions",
        "llm_usage",
        "redaction_placeholders",
        "credit_accounts",
        "credit_ledger",
    }


def _copy_with(*tables) -> MetaData:
    metadata = MetaData()
    for table in Base.metadata.tables.values():
        table.to_metadata(metadata)
    for name, *columns in tables:
        Table(name, metadata, Column("id", Uuid, primary_key=True), *columns)
    return metadata


@pytest.mark.parametrize(
    ("name", "column"),
    [
        ("user_photos", lambda: Column("user_id", ForeignKey("users.id"))),
        # Two hops away: requests -> users.
        ("request_files", lambda: Column("request_id", ForeignKey("requests.id"))),
        ("chat_drafts", lambda: Column("scope_id", Uuid)),
    ],
)
def test_a_new_user_linked_table_breaks_the_guard(name, column) -> None:
    extra = [column()]
    if name == "chat_drafts":
        extra.append(Column("scope_type", String))
    assert uncovered_tables(_copy_with((name, *extra))) == {name}


def test_an_unlinked_table_does_not_need_a_policy() -> None:
    assert uncovered_tables(_copy_with(("glossary", Column("term", String)))) == set()


# --- endpoint (mock DB) -----


def _user(role="client", **extra) -> User:
    return User(
        id=uuid.uuid4(),
        email=f"{role}@example.com",
        role=role,
        password_hash=hash_password(PASSWORD),
        created_at=datetime(2026, 12, 1),
        **extra,
    )


@pytest.fixture
def api(tmp_path):
    db = Mock(spec=Session)
    acting = {"user": _user()}
    db.get.side_effect = lambda _model, _id, **_kw: acting["user"]
    limiter = InMemoryRateLimiter(max_failures_per_email=3)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: acting["user"]
    app.dependency_overrides[get_login_rate_limiter] = lambda: limiter
    app.dependency_overrides[get_verification_store] = lambda: Mock()
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, db, acting
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def service(monkeypatch):
    """The deletion service as the route sees it; records its calls."""
    calls = []

    def fake(db, *, user_id, now):
        calls.append(user_id)
        db.get(User, user_id).deleted_at = datetime(2026, 12, 10, 12, 0)
        return DeletionResult({"conversations": 2})

    monkeypatch.setattr("app.account.router.delete_user_personal_data", fake)
    return calls


@pytest.mark.parametrize(
    "body",
    [
        {"password": PASSWORD, "confirm": "delete"},
        {"password": PASSWORD, "confirm": "yes"},
        {"password": PASSWORD},
        {"confirm": "DELETE"},
        {"password": "", "confirm": "DELETE"},
    ],
)
def test_bad_body_is_422_and_never_echoes_the_password(api, service, body) -> None:
    client, db, _ = api
    resp = client.post(URL, json=body)
    assert resp.status_code == 422
    assert PASSWORD not in resp.text
    assert service == []
    db.commit.assert_not_called()


def test_wrong_password_is_403_and_deletes_nothing(api, service) -> None:
    client, db, _ = api
    resp = client.post(URL, json={**BODY, "password": "wrong"})
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Wrong password"
    assert service == []
    db.commit.assert_not_called()


def test_wrong_passwords_are_rate_limited_like_login(api, service) -> None:
    client, _, _ = api
    for _ in range(3):
        assert client.post(URL, json={**BODY, "password": "x"}).status_code == 403
    resp = client.post(URL, json=BODY)  # even the right one, while blocked
    assert resp.status_code == 429
    assert int(resp.headers["Retry-After"]) > 0
    assert service == []


def test_admin_is_409(api) -> None:
    client, db, acting = api
    acting["user"] = _user("admin")
    resp = client.post(URL, json=BODY)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == deletion.ADMIN_NOT_DELETABLE
    db.commit.assert_not_called()


def test_no_login_is_401(api, service) -> None:
    client, _, _ = api
    del app.dependency_overrides[get_current_user]
    assert client.post(URL, json=BODY).status_code == 401
    assert service == []


def test_works_without_consent(api, service, monkeypatch) -> None:
    client, _, _ = api
    monkeypatch.setattr(
        "app.legal.dependencies.missing_account_consents",
        lambda *_: ["terms", "privacy"],
    )
    assert client.get("/client/lawyers").status_code == 403  # gated elsewhere
    assert client.post(URL, json=BODY).status_code == 200


def test_success_commits_once_and_reports_counts(api, service) -> None:
    client, db, acting = api
    token = create_access_token(str(acting["user"].id))
    resp = client.post(URL, json=BODY, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "status": "deleted",
        "deleted_at": "2026-12-10T12:00:00Z",
        "counts": {"conversations": 2, "verification_files": 0},
    }
    assert service == [acting["user"].id]
    db.commit.assert_called_once()
    with pytest.raises(jwt.InvalidTokenError, match="revoked"):
        decode_access_token(token)


def test_lawyer_files_are_purged_after_the_commit(api, monkeypatch) -> None:
    client, db, _ = api
    profile_id = uuid.uuid4()
    order = []
    store = Mock()
    store.purge_profile.side_effect = lambda pid: order.append(("purge", pid)) or 2
    db.commit.side_effect = lambda: order.append(("commit", None))
    app.dependency_overrides[get_verification_store] = lambda: store

    def fake(db, *, user_id, now):
        db.get(User, user_id).deleted_at = datetime(2026, 12, 10)
        return DeletionResult({}, lawyer_profile_id=profile_id)

    monkeypatch.setattr("app.account.router.delete_user_personal_data", fake)
    resp = client.post(URL, json=BODY)
    assert resp.json()["counts"]["verification_files"] == 2
    assert order == [("commit", None), ("purge", profile_id)]


# --- a tombstoned user's tokens -----


def test_deleted_users_tokens_are_rejected() -> None:
    user = _user(deleted_at=datetime(2026, 12, 10))
    db = Mock(spec=Session)
    db.scalar.return_value = user
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as client:
            token = create_access_token(str(user.id))
            resp = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 401
    finally:
        app.dependency_overrides.clear()
