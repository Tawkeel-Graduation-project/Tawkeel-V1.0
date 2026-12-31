"""Delete my data (SCRUM-560) against PostgreSQL: every row deleted, anonymized
or kept per ``deletion.POLICY``; login and old tokens fail; idempotent; lawyers;
rollback; the migration's consent trigger."""

import importlib.util
import os
import uuid
from datetime import datetime, time
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.intake.agent import new_intake_state
from services.intake.summary import approve_summary
from services.legal.consent import record_consent
from services.requests.send import send_request
from services.requests.service import accept_request, decline_request
from services.security import deletion
from services.security.deletion import delete_user_personal_data
from services.security.verification_storage import EncryptedVerificationStore
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.account.router import get_verification_store
from app.auth.rate_limit import InMemoryRateLimiter, get_login_rate_limiter
from app.auth.security import create_access_token, hash_password
from app.db.models import (
    AuditEvent,
    AvailabilityBlock,
    AvailabilitySlot,
    Case,
    Consent,
    Conversation,
    Document,
    LawyerProfile,
    LlmUsage,
    Meeting,
    Message,
    Notification,
    RedactionPlaceholder,
    Request,
    User,
    Workflow,
)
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

MIGRATION = "5b7d3e9a1c20"
PASSWORD = "correct horse battery staple"
SECRET_NOTE = "client admitted to forging the contract"
VALUES = {
    "facts": "فصلني صاحب العمل بدون إخطار",
    "niche": "labor",
    "parties": "صاحب العمل",
    "key_dates": "يناير 2026",
    "urgency": "soon",
    "city": "طنطا",
    "budget": "حوالي 3000 جنيه",
    "documents": None,
    "deadlines": None,
    "preferred_times": "بعد الخامسة",
}


@pytest.fixture(scope="module")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    if "deleted_at" not in {c["name"] for c in inspect(engine).get_columns("users")}:
        pytest.fail("users.deleted_at missing; run alembic upgrade head", pytrace=False)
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
def store(tmp_path):
    return EncryptedVerificationStore(tmp_path, secret="test-secret-" + "x" * 32)


@pytest.fixture
def api(db, store):
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_login_rate_limiter] = lambda: InMemoryRateLimiter()
    app.dependency_overrides[get_verification_store] = lambda: store
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


# --- builders -----


def _user(db: Session, role: str = "client") -> User:
    user = User(
        role=role,
        email=f"{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password(PASSWORD),
        full_name="سارة أحمد",
    )
    db.add(user)
    db.flush()
    record_consent(db, user.id, "terms", None)
    db.commit()
    return user


def _lawyer(db: Session) -> LawyerProfile:
    user = _user(db, role="lawyer")
    profile = LawyerProfile(
        user_id=user.id,
        niches=["labor"],
        city="طنطا",
        fee_min=500,
        fee_max=1500,
        years_experience=7,
        bio="محامٍ عمالي",
        bar_card_number="BAR-1",
        rating=4.5,
        verified=True,
        verified_at=datetime(2026, 1, 1),
    )
    db.add(profile)
    db.commit()
    return profile


def _intake(db: Session, owner: User) -> Workflow:
    conversation = Conversation(user_id=owner.id, type="qa")
    db.add(conversation)
    db.flush()
    db.add(Message(conversation_id=conversation.id, sender="user", content="فصلت"))
    intake = new_intake_state()
    for f, v in VALUES.items():
        intake["fields"][f] = (
            {"status": "provided", "value": v}
            if v
            else {"status": "not_provided", "value": None}
        )
    intake["complete"] = True
    wf = Workflow(
        kind="intake",
        status="awaiting_approval",
        conversation_id=conversation.id,
        state={
            "phase": "SUMMARY_REVIEW",
            "context": {"messages": []},
            "intake": intake,
        },
    )
    db.add(wf)
    db.flush()
    approve_summary(db, wf.id, dict(VALUES), actor_id=owner.id)
    db.commit()
    return wf


def _placeholder(db, scope_type, scope_id) -> None:
    db.add(
        RedactionPlaceholder(
            scope_type=scope_type,
            scope_id=scope_id,
            entity_type="PHONE",
            placeholder=f"[PHONE_{uuid.uuid4().hex[:4]}]",
            original_value="01001234567",
            lookup_key=uuid.uuid4().hex,
        )
    )


def _usage(db, user_id) -> LlmUsage:
    row = LlmUsage(
        user_id=user_id,
        provider="openai",
        model="gpt",
        purpose="chat",
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        cost_usd_micros=42,
    )
    db.add(row)
    return row


def _full_client(db: Session) -> dict:
    """A client with an intake, chat, a declined and an accepted request (open
    case), redaction values in both scopes, usage rows, documents, a meeting,
    notifications and a lawyer note on the case."""
    client = _user(db)
    declining, accepting = _lawyer(db), _lawyer(db)
    wf = _intake(db, client)
    declined = send_request(db, wf.id, declining.id, actor_id=client.id)
    decline_request(db, declined, "مشغول", actor_id=declining.user_id)
    db.commit()
    accepted = send_request(db, wf.id, accepting.id, actor_id=client.id)
    case = accept_request(db, accepted, actor_id=accepting.user_id)
    db.flush()
    log_event(
        db,
        actor_id=accepting.user_id,
        action=AuditAction.CASE_NOTES_UPDATED,
        case_id=case.id,
        before={"notes": None},
        after={"notes": SECRET_NOTE},
    )
    lawyer_chat = Conversation(user_id=accepting.user_id, type="case", case_id=case.id)
    db.add(lawyer_chat)
    _placeholder(db, "conversation", wf.conversation_id)
    _placeholder(db, "case", case.id)
    usage = _usage(db, client.id)
    db.add_all(
        [
            Document(owner_id=client.id, type="contract_review", content={"t": "عقد"}),
            Document(owner_id=accepting.user_id, case_id=case.id, type="case_prep"),
            Meeting(
                request_id=accepted.id,
                client_id=client.id,
                lawyer_id=accepting.id,
                starts_at=datetime(2026, 12, 20, 10),
                ends_at=datetime(2026, 12, 20, 11),
            ),
            Notification(
                user_id=client.id,
                type="request_accepted",
                target_type="request",
            ),
            Notification(
                user_id=accepting.user_id,
                request_id=accepted.id,
                type="request_received",
                target_type="request",
                target_id=accepted.id,
            ),
        ]
    )
    db.commit()
    return {
        "client": client,
        "lawyers": (declining, accepting),
        "workflow": wf,
        "conversation_id": wf.conversation_id,
        "requests": (declined.id, accepted.id),
        "case_id": case.id,
        "lawyer_chat": lawyer_chat.id,
        "usage_id": usage.id,
    }


def _count(db, model, *where) -> int:
    return db.scalar(select(func.count()).select_from(model).where(*where))


def _auth(user: User) -> dict:
    return {"Authorization": f"Bearer {create_access_token(str(user.id))}"}


def _delete(api, user, **body):
    return api.post(
        "/me/delete-data",
        json={"password": PASSWORD, "confirm": "DELETE", **body},
        headers=_auth(user),
    )


# --- a client -----


def test_client_data_is_deleted_anonymized_or_kept_per_policy(db, api) -> None:
    s = _full_client(db)
    client, (_, lawyer) = s["client"], s["lawyers"]
    old_email = client.email
    token = _auth(client)
    other = _usage(db, lawyer.user_id)  # someone else's data stays
    db.commit()

    resp = api.post(
        "/me/delete-data",
        json={"password": PASSWORD, "confirm": "DELETE"},
        headers=token,
    )
    assert resp.status_code == 200, resp.text
    db.expire_all()

    # delete
    req_ids, case_id = s["requests"], s["case_id"]
    assert _count(db, Conversation, Conversation.user_id == client.id) == 0
    assert _count(db, Message, Message.conversation_id == s["conversation_id"]) == 0
    assert _count(db, Workflow, Workflow.id == s["workflow"].id) == 0
    assert _count(db, Request, Request.id.in_(req_ids)) == 0
    assert _count(db, Case, Case.id == case_id) == 0
    assert _count(db, Document, Document.owner_id == client.id) == 0
    assert _count(db, Document, Document.case_id == case_id) == 0
    assert _count(db, Meeting, Meeting.request_id.in_(req_ids)) == 0
    assert _count(db, Notification, Notification.user_id == client.id) == 0
    assert _count(db, Notification, Notification.request_id.in_(req_ids)) == 0
    assert (
        _count(
            db,
            RedactionPlaceholder,
            RedactionPlaceholder.scope_id.in_([s["conversation_id"], case_id]),
        )
        == 0
    )

    # anonymize
    user = db.get(User, client.id)
    assert user.email == f"deleted-{client.id}@deleted.invalid"
    assert user.full_name is None
    assert user.deleted_at is not None
    assert db.get(LlmUsage, s["usage_id"]).user_id is None
    assert db.get(LlmUsage, other.id).user_id == lawyer.user_id

    # keep: consents (unlinked from deleted requests) and audit (unlinked, scrubbed)
    consents = db.scalars(select(Consent).where(Consent.user_id == client.id)).all()
    assert {c.type for c in consents} >= {"terms"}
    assert all(c.request_id is None for c in consents)
    assert _count(db, AuditEvent, AuditEvent.request_id.in_(req_ids)) == 0
    assert _count(db, AuditEvent, AuditEvent.case_id == case_id) == 0
    assert _count(db, AuditEvent, AuditEvent.workflow_id == s["workflow"].id) == 0
    dump = db.scalar(
        text(
            "SELECT string_agg(coalesce(before::text, '') || after::text, ' ')"
            " FROM audit_events"
        )
    )
    assert SECRET_NOTE not in dump
    event = db.scalar(
        select(AuditEvent).where(
            AuditEvent.actor_id == client.id,
            AuditEvent.action == AuditAction.USER_DATA_DELETED.value,
        )
    )
    assert event.after["counts"]["requests"] == 2
    assert event.after["counts"]["cases"] == 1
    assert old_email not in str(event.after)

    # the lawyer's own chat about the deleted case stays, unlinked
    assert db.get(Conversation, s["lawyer_chat"]).case_id is None
    assert db.get(LawyerProfile, lawyer.id).bio == "محامٍ عمالي"

    # signing in and the old token both fail
    login = api.post("/auth/login", json={"email": old_email, "password": PASSWORD})
    assert login.status_code == 401
    assert api.get("/auth/me", headers=token).status_code == 401


def test_deleting_twice_changes_nothing_more(db) -> None:
    s = _full_client(db)
    first = delete_user_personal_data(db, user_id=s["client"].id)
    db.commit()
    stamp = db.get(User, s["client"].id).deleted_at
    events = _count(db, AuditEvent, AuditEvent.actor_id == s["client"].id)

    second = delete_user_personal_data(db, user_id=s["client"].id)
    db.commit()
    assert first.counts["requests"] == 2
    assert not any(second.counts.values())
    assert db.get(User, s["client"].id).deleted_at == stamp
    assert _count(db, AuditEvent, AuditEvent.actor_id == s["client"].id) == events


def test_a_failure_midway_deletes_nothing(db, api, monkeypatch) -> None:
    s = _full_client(db)

    def boom(*_a, **_kw):  # the audit event is written after every delete
        raise RuntimeError("disk full")

    monkeypatch.setattr(deletion, "log_event", boom)
    assert _delete(api, s["client"]).status_code == 500
    db.rollback()  # what closing the request's session does
    db.expire_all()
    assert _count(db, Request, Request.id.in_(s["requests"])) == 2
    assert _count(db, Case, Case.id == s["case_id"]) == 1
    assert _count(db, Message, Message.conversation_id == s["conversation_id"]) == 1
    assert db.get(User, s["client"].id).deleted_at is None


def test_wrong_password_and_confirm_change_nothing(db, api) -> None:
    client = _user(db)
    assert _delete(api, client, password="nope").status_code == 403
    assert _delete(api, client, confirm="delete").status_code == 422
    db.expire_all()
    assert db.get(User, client.id).deleted_at is None


def test_admin_is_refused(db, api) -> None:
    admin = _user(db, role="admin")
    resp = _delete(api, admin)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "admin_not_deletable"
    db.expire_all()
    assert db.get(User, admin.id).deleted_at is None


# --- a lawyer -----


def test_lawyer_with_an_open_case_is_refused(db, api) -> None:
    s = _full_client(db)
    lawyer = db.get(User, s["lawyers"][1].user_id)
    resp = _delete(api, lawyer)
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "code": "open_cases",
        "message": "Close or hand over your open cases first.",
    }
    db.expire_all()
    assert db.get(LawyerProfile, s["lawyers"][1].id).verified is True
    assert db.get(User, lawyer.id).deleted_at is None


def test_lawyer_without_open_cases_is_anonymized(db, api, store) -> None:
    profile = _lawyer(db)
    lawyer = db.get(User, profile.user_id)
    pending_client, old_client = _user(db), _user(db)
    pending = send_request(
        db, _intake(db, pending_client).id, profile.id, actor_id=pending_client.id
    )
    closed = send_request(
        db, _intake(db, old_client).id, profile.id, actor_id=old_client.id
    )
    case = accept_request(db, closed, actor_id=lawyer.id)
    case.status = "closed"
    db.add_all(
        [
            AvailabilitySlot(
                lawyer_id=profile.id, weekday=0, start_time=time(9), end_time=time(12)
            ),
            AvailabilityBlock(
                lawyer_id=profile.id,
                starts_at=datetime(2026, 12, 24),
                ends_at=datetime(2026, 12, 25),
                reason="إجازة",
            ),
            Document(owner_id=lawyer.id, type="verification_id"),
            Document(owner_id=lawyer.id, type="verification_selfie"),
        ]
    )
    db.commit()
    store.save(profile.id, "id_front", b"\xff\xd8\xff\xe0id")
    store.save(profile.id, "selfie", b"\x89PNG\r\n\x1a\nme")

    resp = _delete(api, lawyer)
    assert resp.status_code == 200, resp.text
    assert resp.json()["counts"]["requests_declined"] == 1
    assert resp.json()["counts"]["verification_files"] == 2
    db.expire_all()

    p = db.get(LawyerProfile, profile.id)
    assert p.verified is False
    assert [p.niches, p.city, p.fee_min, p.fee_max, p.bio, p.bar_card_number] == [
        None
    ] * 6
    assert (p.years_experience, p.verified_at, p.rating) == (None, None, None)
    declined = db.get(Request, pending.id)
    assert (declined.status, declined.decline_reason) == ("declined", None)
    # the client's history with this lawyer stays
    assert db.get(Request, closed.id).status == "accepted"
    assert db.get(Case, case.id).status == "closed"
    assert _count(db, AvailabilitySlot, AvailabilitySlot.lawyer_id == profile.id) == 0
    assert _count(db, AvailabilityBlock, AvailabilityBlock.lawyer_id == profile.id) == 0
    assert _count(db, Document, Document.owner_id == lawyer.id) == 0
    assert not store.exists(profile.id, "id_front")
    assert not store.exists(profile.id, "selfie")
    assert db.get(User, lawyer.id).deleted_at is not None


# --- migration -----


def _run_migration(db: Session, step: str) -> None:
    path = next(
        (Path(__file__).parents[1] / "alembic" / "versions").glob(f"{MIGRATION}_*.py")
    )
    spec = importlib.util.spec_from_file_location("deletion_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db.flush()
    with Operations.context(MigrationContext.configure(db.connection())):
        getattr(module, step)()


def _consent_on_request(db) -> Consent:
    client, profile = _user(db), _lawyer(db)
    send_request(db, _intake(db, client).id, profile.id, actor_id=client.id)
    db.commit()
    return db.scalar(
        select(Consent).where(
            Consent.user_id == client.id, Consent.request_id.is_not(None)
        )
    )


def _try(db, sql: str, **params) -> bool:
    with db.begin_nested() as savepoint:
        try:
            db.execute(text(sql), params)
            return True
        except DBAPIError:
            savepoint.rollback()
            return False


def test_consents_allow_only_unlinking_a_request(db) -> None:
    consent = _consent_on_request(db)
    other = {"id": consent.id}
    assert not _try(db, "UPDATE consents SET type = 'x' WHERE id = :id", **other)
    assert not _try(
        db,
        "UPDATE consents SET request_id = NULL, document_version = 'x' WHERE id = :id",
        **other,
    )
    assert _try(db, "UPDATE consents SET request_id = NULL WHERE id = :id", **other)


def test_migration_downgrade_restores_strict_append_only(db) -> None:
    consent = _consent_on_request(db)
    _run_migration(db, "downgrade")
    assert "deleted_at" not in {
        c["name"] for c in inspect(db.connection()).get_columns("users")
    }
    assert not _try(
        db, "UPDATE consents SET request_id = NULL WHERE id = :id", id=consent.id
    )
    _run_migration(db, "upgrade")
    assert _try(
        db, "UPDATE consents SET request_id = NULL WHERE id = :id", id=consent.id
    )
