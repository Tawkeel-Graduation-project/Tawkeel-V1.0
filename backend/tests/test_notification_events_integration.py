"""Notifications emitted by request and verification changes (SCRUM-571),
against PostgreSQL: the receiver, type, link and text of each event, nothing
on rollback, exactly once, never to the actor, and the name rule.

Runs in a rolled-back transaction.
"""

import os
import uuid

import pytest
from fastapi.testclient import TestClient
from services.audit.timeline import SYSTEM_ACTOR_ID
from services.notifications.templates import REJECTION_LINES, TEMPLATES
from services.notifications.types import NotificationType as N
from services.requests.service import transition_request
from services.security.deletion import delete_user_personal_data
from services.security.verification_storage import EncryptedVerificationStore
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.account.router import get_verification_store
from app.auth.dependencies import get_current_user
from app.db.models import LawyerProfile, Notification, Request, User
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

from test_request_send_integration import _intake, _lawyer, _send, _user  # noqa: E402

CLIENT_NAME, LAWYER_NAME = "سارة العميلة", "أ. منى"
NOTE = "ملاحظة سرية من المراجع عن المحامية"


@pytest.fixture(scope="module")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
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
def api(db, tmp_path):
    acting: dict[str, User] = {}
    app.dependency_overrides[get_current_user] = lambda: acting["user"]
    store = EncryptedVerificationStore(
        root=tmp_path, secret="verification-storage-secret-32chars"
    )
    app.dependency_overrides[get_verification_store] = lambda: store

    def session():
        try:
            yield db
        except Exception:
            db.rollback()
            raise

    app.dependency_overrides[get_db] = session

    def act_as(user: User) -> None:
        acting["user"] = user

    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, act_as
    finally:
        app.dependency_overrides.clear()


def _rows(db: Session, user: User) -> list[Notification]:
    db.expire_all()
    return list(
        db.scalars(
            select(Notification)
            .where(Notification.user_id == user.id)
            .order_by(Notification.created_at, Notification.id)
        )
    )


def _feed(api, user: User) -> list[dict]:
    client, act_as = api
    act_as(user)
    resp = client.get("/notifications")
    assert resp.status_code == 200
    return resp.json()["items"]


def _setup(api, db):
    """A client with a name, a verified lawyer, and a sent request."""
    client, act_as = api
    owner = _user(db, name=CLIENT_NAME)
    profile = _lawyer(db, name=LAWYER_NAME)
    lawyer = db.get(User, profile.user_id)
    act_as(owner)
    wf = _intake(db, owner)
    request_id = _send(client, wf, profile).json()["id"]
    return owner, lawyer, profile, wf, request_id


# --- requests ------------------------------------------------------------------------


def test_a_sent_request_notifies_the_lawyer_without_the_client_name(api, db) -> None:
    client, act_as = api
    owner, lawyer, _, _, request_id = _setup(api, db)

    [row] = _rows(db, lawyer)
    assert (row.type, row.target_type, str(row.target_id)) == (
        "request_received",
        "request",
        request_id,
    )
    [item] = _feed(api, lawyer)
    assert item["link"] == f"/lawyer/requests/{request_id}"
    assert item["message"] == TEMPLATES[(N.REQUEST_RECEIVED, "lawyer")][1]
    assert CLIENT_NAME not in item["message"]  # not before accepting
    assert _rows(db, owner) == []  # the sender isn't notified

    act_as(lawyer)
    assert client.post(f"/lawyer/requests/{request_id}/accept").status_code == 200
    # Rendered when read: once accepted, the lawyer may see the client's name.
    [item] = _feed(api, lawyer)
    assert CLIENT_NAME in item["message"]


def test_accept_notifies_the_client(api, db) -> None:
    client, act_as = api
    owner, lawyer, _, wf, request_id = _setup(api, db)
    act_as(lawyer)
    client.post(f"/lawyer/requests/{request_id}/accept")

    [item] = _feed(api, owner)
    assert item["type"] == "request_accepted"
    assert item["link"] == f"/client/requests/{wf.id}"
    assert LAWYER_NAME in item["message"]  # a client always sees the lawyer
    assert [r.type for r in _rows(db, lawyer)] == ["request_received"]


def test_a_lawyer_decline_notifies_the_client(api, db) -> None:
    client, act_as = api
    owner, lawyer, _, wf, request_id = _setup(api, db)
    act_as(lawyer)
    client.post(f"/lawyer/requests/{request_id}/decline", json={"reason": "مشغول"})

    [item] = _feed(api, owner)
    assert item["type"] == "request_declined"
    assert item["link"] == f"/client/requests/{wf.id}"
    assert "مشغول" not in item["message"]  # the reason is on the request page


def test_an_unverify_tells_the_client_the_lawyer_is_unavailable(api, db) -> None:
    client, act_as = api
    owner, lawyer, profile, wf, _ = _setup(api, db)
    admin = _user(db, role="admin")
    act_as(admin)
    client.post(f"/admin/lawyers/{profile.id}/unverify")

    [item] = _feed(api, owner)
    assert item["type"] == "request_lawyer_unavailable"
    assert item["message"] == TEMPLATES[(N.REQUEST_LAWYER_UNAVAILABLE, "client")][1]
    assert LAWYER_NAME not in item["message"]
    assert item["link"] == f"/client/requests/{wf.id}"
    assert _rows(db, admin) == []  # never the actor
    assert [r.type for r in _rows(db, lawyer)] == ["request_received"]

    # Exactly once: unverifying again emits nothing.
    act_as(admin)
    client.post(f"/admin/lawyers/{profile.id}/unverify")
    assert len(_rows(db, owner)) == 1


def test_a_lawyer_deleting_their_data_tells_the_client(api, db) -> None:
    owner, _, profile, _, _ = _setup(api, db)
    delete_user_personal_data(db, user_id=profile.user_id)
    db.commit()
    assert [r.type for r in _rows(db, owner)] == ["request_lawyer_unavailable"]


def test_expiry_and_cancel_notify_through_the_transition(api, db) -> None:
    owner, lawyer, _, _, request_id = _setup(api, db)
    expired = db.get(Request, uuid.UUID(request_id))
    transition_request(db, expired, "expired", SYSTEM_ACTOR_ID)
    db.commit()
    assert [r.type for r in _rows(db, owner)] == ["request_expired"]
    # One transaction: same created_at, so compare without order.
    assert sorted(r.type for r in _rows(db, lawyer)) == [
        "request_expired",
        "request_received",
    ]
    lawyer_item = next(i for i in _feed(api, lawyer) if i["type"] == "request_expired")
    assert lawyer_item["link"] == f"/lawyer/requests/{request_id}"

    client, act_as = api
    act_as(owner)
    second = _send(client, _intake(db, owner), _lawyer(db)).json()["id"]
    other_lawyer = db.get(
        User,
        db.get(LawyerProfile, db.get(Request, uuid.UUID(second)).lawyer_id).user_id,
    )
    transition_request(db, db.get(Request, uuid.UUID(second)), "cancelled", owner.id)
    db.commit()
    # One transaction: same created_at, so compare without order.
    assert sorted(r.type for r in _rows(db, other_lawyer)) == [
        "request_cancelled",
        "request_received",
    ]
    assert [r.type for r in _rows(db, owner)] == ["request_expired"]  # the actor


def test_a_failed_commit_emits_nothing(api, db, monkeypatch) -> None:
    client, act_as = api
    owner, lawyer, _, _, request_id = _setup(api, db)
    act_as(lawyer)

    def failing_commit():
        raise RuntimeError("the database went away")

    monkeypatch.setattr(db, "commit", failing_commit)
    assert client.post(f"/lawyer/requests/{request_id}/accept").status_code == 500
    monkeypatch.undo()

    assert _rows(db, owner) == []
    assert db.get(Request, uuid.UUID(request_id)).status == "sent"


# --- verification --------------------------------------------------------------------


def _pending_lawyer(db) -> LawyerProfile:
    profile = _lawyer(db, verified=False, name=LAWYER_NAME)
    profile.verification_status = "pending"
    db.commit()
    return profile


@pytest.mark.parametrize("path", ["verification/approve", "verify"])
def test_approval_notifies_the_lawyer_once(api, db, path) -> None:
    client, act_as = api
    profile = _pending_lawyer(db)
    lawyer, admin = db.get(User, profile.user_id), _user(db, role="admin")
    act_as(admin)
    assert client.post(f"/admin/lawyers/{profile.id}/{path}").status_code == 200

    [item] = _feed(api, lawyer)
    assert item["type"] == "verification_approved"
    assert item["link"] == "/lawyer/verification"
    assert item["target_id"] == str(profile.id)
    # A replay (409 for the queue, a no-op for /verify) emits nothing new.
    act_as(admin)
    client.post(f"/admin/lawyers/{profile.id}/{path}")
    assert len(_rows(db, lawyer)) == 1
    assert _rows(db, admin) == []


def test_a_rejection_carries_the_code_never_the_note(api, db) -> None:
    client, act_as = api
    profile = _pending_lawyer(db)
    lawyer, admin = db.get(User, profile.user_id), _user(db, role="admin")
    act_as(admin)
    resp = client.post(
        f"/admin/lawyers/{profile.id}/verification/reject",
        json={"reason_code": "mismatch_name", "note": NOTE},
    )
    assert resp.status_code == 200

    [row] = _rows(db, lawyer)
    assert row.params == {"reason_code": "mismatch_name"}
    [item] = _feed(api, lawyer)
    assert item["type"] == "verification_rejected"
    assert REJECTION_LINES["mismatch_name"] in item["message"]
    assert NOTE not in item["message"] and NOTE not in str(row.params)
    assert item["link"] == "/lawyer/verification"
    assert _rows(db, admin) == []
