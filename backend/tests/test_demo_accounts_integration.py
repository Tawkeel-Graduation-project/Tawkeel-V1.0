"""Demo seed and reset (SCRUM-443) against PostgreSQL: idempotent, and only the
demo accounts' rows ever change."""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from services.accounts.demo import DEMO_EMAIL_DOMAIN
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.audit.timeline import request_timeline
from services.credits.service import (
    Policy,
    Subject,
    balance_of,
    consume_credit,
)
from services.guest.claim import claim_guest_session
from services.guest.sessions import TOKEN_PREFIX, hash_value
from services.intake.agent import new_intake_state
from services.intake.summary import approve_summary
from services.matching.service import match_intake
from services.requests import send as send_module
from services.requests.send import (
    LawyerUnavailableError,
    list_verified_lawyers,
    send_request,
)
from services.requests.service import accept_request, decline_request
from services.security.deletion import delete_user_personal_data, user_linked_tables
from sqlalchemy import create_engine, func, select, true
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.auth.email import normalize_email
from app.auth.refresh_tokens import revoke_all, rotate, start_family
from app.auth.security import create_access_token, hash_password, verify_password
from app.core.config import get_settings
from app.db.models import (
    AuditEvent,
    AvailabilityBlock,
    AvailabilitySlot,
    Base,
    Case,
    Consent,
    Conversation,
    Document,
    EmailToken,
    GuestSession,
    LawyerProfile,
    LlmUsage,
    Meeting,
    Message,
    Notification,
    RedactionPlaceholder,
    RefreshToken,
    Request,
    User,
    Workflow,
)
from scripts import reset_demo as reset_module
from scripts import seed as seed_module
from scripts.demo_data import (
    CLIENT,
    DEMO_ACCOUNTS,
    DEMO_PROFILE_IDS,
    DEMO_USER_IDS,
    LAWYER_FIRST,
    LAWYER_OTHER,
    LAWYER_SECOND,
    DemoSetupError,
    database_hosts,
    database_name,
    demo_password,
    describe_database,
    ensure_demo_accounts,
    is_local_database,
)
from scripts.reset_demo import RESET_RULES, reset_demo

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

PASSWORD = "rehearsal-Only-7391"
REMOTE = "postgresql://owner:s3cret-pw@dpg-example.render.com:5432/tawkeel"
SECRET_NOTE = "ملاحظة خاصة بالمحامي"
VALUES = {
    "facts": "فصلني صاحب العمل شفوياً دون إخطار",
    "niche": "labor",
    "parties": "شركة خاصة",
    "key_dates": "أول ديسمبر 2026",
    "urgency": "soon",
    "city": "القاهرة",
    "budget": "في حدود 3000 جنيه",
    "documents": "عقد العمل",
    "deadlines": None,
    "preferred_times": None,
}


@pytest.fixture(scope="module")
def test_engine():
    engine = create_engine(
        test_db_url.replace("postgresql://", "postgresql+psycopg://", 1),
        pool_pre_ping=True,
    )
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
def demo(db):
    ensure_demo_accounts(db, PASSWORD)
    db.commit()
    return db


# --- helpers -----


def _snapshot(db: Session) -> dict[str, list[dict]]:
    """Every row of every table, as plain values."""
    db.flush()
    db.expire_all()
    tables = Base.metadata.sorted_tables
    return {
        t.name: sorted(
            (dict(row) for row in db.execute(select(t)).mappings()), key=repr
        )
        for t in tables
        if t.name != "legal_chunks"
    }


def _count(db: Session, model, *where) -> int:
    return db.scalar(select(func.count()).select_from(model).where(*where))


def _real_user(db: Session, role: str) -> User:
    user = User(
        role=role,
        email=f"{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password("someone else's password"),
        full_name="شخص حقيقي",
    )
    db.add(user)
    db.flush()
    return user


def _real_lawyer(db: Session) -> LawyerProfile:
    user = _real_user(db, "lawyer")
    profile = LawyerProfile(user_id=user.id, niches=["labor"], verified=True)
    db.add(profile)
    db.flush()
    return profile


def _intake(db: Session, client_id: uuid.UUID) -> Workflow:
    """A chat and an approved intake, as the app leaves them."""
    conversation = Conversation(user_id=client_id, type="qa")
    db.add(conversation)
    db.flush()
    db.add(Message(conversation_id=conversation.id, sender="user", content="سؤال"))
    intake = new_intake_state()
    for name, value in VALUES.items():
        intake["fields"][name] = {
            "status": "provided" if value else "not_provided",
            "value": value,
        }
    intake["complete"] = True
    run = Workflow(
        kind="intake",
        status="awaiting_approval",
        conversation_id=conversation.id,
        state={
            "phase": "SUMMARY_REVIEW",
            "context": {"messages": []},
            "intake": intake,
        },
    )
    db.add(run)
    db.flush()
    approve_summary(db, run.id, dict(VALUES), actor_id=client_id)
    return run


def _play(
    db: Session, client_id: uuid.UUID, lawyer_id: uuid.UUID, lawyer_user: uuid.UUID
) -> tuple[Request, Case]:
    """The demo script's rows: intake, request, acceptance, case and notes, plus
    one row in every other table a user can fill."""
    run = _intake(db, client_id)
    request = send_request(db, run.id, lawyer_id, actor_id=client_id)
    case = accept_request(db, request, actor_id=lawyer_user)
    case.notes = SECRET_NOTE
    log_event(
        db,
        actor_id=lawyer_user,
        action=AuditAction.CASE_NOTES_UPDATED,
        case_id=case.id,
        before={"notes": None},
        after={"notes": SECRET_NOTE},
    )
    db.add(Conversation(user_id=lawyer_user, type="case_research", case_id=case.id))
    db.add(Workflow(kind="case_prep", case_id=case.id, request_id=request.id))
    for scope_type, scope_id in (
        ("conversation", run.conversation_id),
        ("case", case.id),
    ):
        db.add(
            RedactionPlaceholder(
                scope_type=scope_type,
                scope_id=scope_id,
                entity_type="PERSON",
                placeholder="[شخص_1]",
                original_value="x",
                lookup_key=uuid.uuid4().hex,
            )
        )
    start = datetime(2027, 1, 5, 10)
    db.add_all(
        [
            Document(owner_id=client_id, type="upload"),
            Document(owner_id=lawyer_user, case_id=case.id, type="case_prep"),
            Meeting(
                request_id=request.id,
                client_id=client_id,
                lawyer_id=request.lawyer_id,
                starts_at=start,
                ends_at=start + timedelta(minutes=30),
            ),
            Notification(
                user_id=client_id, type="request_accepted", target_type="request"
            ),
            Notification(
                user_id=lawyer_user,
                request_id=request.id,
                type="request_received",
                target_type="request",
                target_id=request.id,
            ),
            EmailToken(
                user_id=client_id,
                purpose="verify_email",
                token_hash=uuid.uuid4().hex,
                expires_at=datetime(2027, 1, 1, tzinfo=UTC),
            ),
            RefreshToken(
                user_id=client_id,
                family_id=uuid.uuid4(),
                token_hash=uuid.uuid4().hex,
                family_started_at=datetime(2026, 12, 25, tzinfo=UTC),
                expires_at=datetime(2027, 1, 8, tzinfo=UTC),
            ),
            LlmUsage(
                user_id=client_id,
                provider="mock",
                model="m",
                purpose="chat",
                prompt_tokens=1,
                completion_tokens=1,
                total_tokens=2,
                cost_usd_micros=0,
            ),
        ]
    )
    db.commit()
    return request, case


def _play_demo(db: Session, lawyer=LAWYER_FIRST) -> tuple[Request, Case]:
    return _play(db, CLIENT.user_id, lawyer.profile_id, lawyer.user_id)


def _demo_leftovers(db: Session) -> dict[str, int]:
    demo_requests = select(Request.id).where(
        Request.client_id.in_(DEMO_USER_IDS) | Request.lawyer_id.in_(DEMO_PROFILE_IDS)
    )
    return {
        "requests": _count(db, Request, Request.id.in_(demo_requests)),
        "cases": _count(db, Case, Case.lawyer_id.in_(DEMO_PROFILE_IDS)),
        "chats": _count(db, Conversation, Conversation.user_id.in_(DEMO_USER_IDS)),
        "documents": _count(db, Document, Document.owner_id.in_(DEMO_USER_IDS)),
        "notifications": _count(
            db, Notification, Notification.user_id.in_(DEMO_USER_IDS)
        ),
        "email_tokens": _count(db, EmailToken, EmailToken.user_id.in_(DEMO_USER_IDS)),
        "refresh_tokens": _count(
            db, RefreshToken, RefreshToken.user_id.in_(DEMO_USER_IDS)
        ),
        "usage": _count(db, LlmUsage, LlmUsage.user_id.in_(DEMO_USER_IDS)),
        "time off": _count(
            db, AvailabilityBlock, AvailabilityBlock.lawyer_id.in_(DEMO_PROFILE_IDS)
        ),
    }


# --- seed -----


def test_demo_seed_creates_only_the_four_accounts(db) -> None:
    before = _snapshot(db)
    assert ensure_demo_accounts(db, PASSWORD) == 4
    after = _snapshot(db)

    changed = {name for name in after if after[name] != before[name]}
    assert changed == {"users", "lawyer_profiles", "availability_slots", "consents"}
    new = [u for u in after["users"] if u not in before["users"]]
    # No admin: its password is shared, and it could act on real users.
    assert sorted(u["role"] for u in new) == [
        "client",
        "lawyer",
        "lawyer",
        "lawyer",
    ]
    for user in new:
        assert user["email"].endswith("@demo.tawkeel.test")
        assert user["phone"] is None
        assert user["email_verified_at"] is not None
        assert verify_password(PASSWORD, user["password_hash"])[0]


def test_demo_seed_twice_changes_nothing(demo) -> None:
    before = _snapshot(demo)
    assert ensure_demo_accounts(demo, PASSWORD) == 0
    assert _snapshot(demo) == before


def test_demo_seed_restores_a_changed_account(demo) -> None:
    client = demo.get(User, CLIENT.user_id)
    client.full_name, client.phone = "اسم آخر", "+201000000000"
    profile = demo.get(LawyerProfile, LAWYER_FIRST.profile_id)
    profile.verified, profile.verification_status = False, "not_submitted"
    profile.rating, profile.fee_min = None, 9000
    slot = demo.scalars(
        select(AvailabilitySlot).where(AvailabilitySlot.lawyer_id == profile.id)
    ).first()
    demo.delete(slot)
    start = datetime(2027, 1, 1)
    demo.add(AvailabilityBlock(lawyer_id=profile.id, starts_at=start, ends_at=start))
    demo.commit()

    assert ensure_demo_accounts(demo, "another-Rehearsal-52") == 0
    assert client.full_name == CLIENT.full_name and client.phone is None
    assert verify_password("another-Rehearsal-52", client.password_hash)[0]
    assert client.password_changed_at is not None
    assert profile.verified and profile.verification_status == "approved"
    assert (profile.rating, profile.fee_min) == (4.7, 1000)
    slots = AvailabilitySlot.lawyer_id == profile.id
    assert _count(demo, AvailabilitySlot, slots) == len(LAWYER_FIRST.slots)
    assert _demo_leftovers(demo)["time off"] == 0


def test_a_new_demo_password_ends_the_old_refresh_tokens(demo) -> None:
    settings, real = get_settings(), _real_user(demo, "client")
    old = {
        user_id: start_family(demo, demo.get(User, user_id), settings).raw_token
        for user_id in (*DEMO_USER_IDS, real.id)
    }
    demo.commit()

    ensure_demo_accounts(demo, PASSWORD)  # the same password: still signed in
    demo.commit()
    old = {
        user_id: rotate(demo, token, settings).raw_token
        for user_id, token in old.items()
    }

    ensure_demo_accounts(demo, "another-Rehearsal-52")
    demo.commit()
    for user_id in DEMO_USER_IDS:
        assert rotate(demo, old[user_id], settings) is None
    assert rotate(demo, old[real.id], settings) is not None
    # Signing in with the new password works.
    assert start_family(demo, demo.get(User, CLIENT.user_id), settings) is not None


def test_demo_account_deleted_in_the_app_comes_back(demo) -> None:
    delete_user_personal_data(demo, user_id=CLIENT.user_id)
    demo.commit()
    assert ensure_demo_accounts(demo, PASSWORD) == 0
    client = demo.get(User, CLIENT.user_id)
    assert (client.email, client.deleted_at) == (CLIENT.email, None)


@pytest.mark.parametrize("command", [ensure_demo_accounts, reset_demo])
def test_an_account_that_only_looks_like_ours_is_refused(db, command) -> None:
    # Someone else holds the email of a demo account, in any letter case.
    stranger = _real_user(db, "client")
    stranger.email = CLIENT.email.upper()
    db.commit()
    before = _snapshot(db)
    with pytest.raises(DemoSetupError, match="different account"):
        command(db, PASSWORD)
    assert _snapshot(db) == before


@pytest.mark.parametrize("command", [ensure_demo_accounts, reset_demo])
def test_our_id_with_another_email_or_role_is_refused(demo, command) -> None:
    client = demo.get(User, CLIENT.user_id)
    client.email = "real.person@example.com"
    demo.commit()
    with pytest.raises(DemoSetupError, match="different account"):
        command(demo, PASSWORD)
    client.email, client.role = CLIENT.email, "admin"
    demo.commit()
    with pytest.raises(DemoSetupError, match="expected role client"):
        command(demo, PASSWORD)


def _matched(db: Session, client_id: uuid.UUID) -> list[uuid.UUID]:
    found = match_intake(
        db,
        _intake(db, client_id),
        client_id=client_id,
        now=datetime(2027, 1, 4, 9, tzinfo=UTC),
    )
    return [m.candidate.id for m in found.result.matches]


def _listed(db: Session, client_id: uuid.UUID) -> set[uuid.UUID]:
    return {profile.id for profile, _ in list_verified_lawyers(db, client_id)}


def test_a_real_client_never_gets_a_demo_lawyer(demo) -> None:
    real, client = _real_lawyer(demo), _real_user(demo, "client")
    # Looks similar, but is not the demo domain.
    client.email = "someone@demo.tawkeel.test.example.com"
    demo.flush()

    for lawyers in (_matched(demo, client.id), _listed(demo, client.id)):
        assert real.id in lawyers
        assert not set(lawyers) & set(DEMO_PROFILE_IDS)
    with pytest.raises(LawyerUnavailableError):  # not by its id either
        send_request(
            demo,
            _intake(demo, client.id).id,
            LAWYER_FIRST.profile_id,
            actor_id=client.id,
        )


def _test_lawyer(db: Session, email: str) -> LawyerProfile:
    profile = _real_lawyer(db)
    db.get(User, profile.user_id).email = email
    db.flush()
    return profile


@pytest.mark.parametrize(
    "email", ["old_seed.lawyer@tawkeel.test", "Someone@Other.TEST"]
)
def test_no_test_address_is_a_real_lawyer(demo, email) -> None:
    fake, real = _test_lawyer(demo, email), _real_lawyer(demo)
    client = _real_user(demo, "client")

    for lawyers in (_matched(demo, client.id), _listed(demo, client.id)):
        assert real.id in lawyers and fake.id not in lawyers
    with pytest.raises(LawyerUnavailableError):
        send_request(demo, _intake(demo, client.id).id, fake.id, actor_id=client.id)

    # A development client still gets the development lawyers, and only those.
    client.email = "dev.client@tawkeel.test"
    demo.flush()
    listed = _listed(demo, client.id)
    assert fake.id in listed
    assert not listed & {real.id, *DEMO_PROFILE_IDS}


@pytest.mark.parametrize("domain", ["latest", "test.example.com", "contest"])
def test_a_domain_that_only_resembles_test_is_real(demo, domain) -> None:
    lawyer = _test_lawyer(demo, f"lawyer@{domain}")
    assert lawyer.id in _listed(demo, _real_user(demo, "client").id)


def test_the_demo_client_gets_only_demo_lawyers(demo) -> None:
    real = _real_lawyer(demo)
    _test_lawyer(demo, "old_seed.lawyer@tawkeel.test")

    assert _matched(demo, CLIENT.user_id) == [
        LAWYER_FIRST.profile_id,
        LAWYER_SECOND.profile_id,
    ]
    assert _listed(demo, CLIENT.user_id) == set(DEMO_PROFILE_IDS)
    with pytest.raises(LawyerUnavailableError):
        send_request(
            demo, _intake(demo, CLIENT.user_id).id, real.id, actor_id=CLIENT.user_id
        )


def test_nobody_can_register_a_demo_address() -> None:
    with pytest.raises(ValueError):
        normalize_email(f"new@{DEMO_EMAIL_DOMAIN}")


def test_ranking_shows_two_labour_lawyers_and_hides_the_best_rated(demo) -> None:
    matches = match_intake(
        demo,
        _intake(demo, CLIENT.user_id),
        client_id=CLIENT.user_id,
        now=datetime(2027, 1, 4, 9, tzinfo=UTC),
    )
    ranked = [m.candidate.id for m in matches.result.matches]
    assert ranked == [LAWYER_FIRST.profile_id, LAWYER_SECOND.profile_id]
    assert LAWYER_OTHER.profile["rating"] > LAWYER_FIRST.profile["rating"]
    assert all(m.within_budget for m in matches.result.matches)


# --- reset -----


def test_every_user_linked_table_has_a_reset_rule() -> None:
    """A new table linked to a user must say here what the reset does with it."""
    assert user_linked_tables(Base.metadata) == RESET_RULES.keys()


def test_reset_removes_everything_the_demo_produced(demo) -> None:
    request, case = _play_demo(demo)
    request_id, case_id = request.id, case.id
    audit_rows = _count(demo, AuditEvent)
    consent_rows = _count(demo, Consent)

    result = reset_demo(demo, PASSWORD)
    demo.commit()

    assert set(_demo_leftovers(demo).values()) == {0}
    assert result.kept_requests == 0 and result.created == 0
    assert _count(demo, Workflow, Workflow.request_id == request_id) == 0
    placeholders = RedactionPlaceholder.scope_id == case_id
    assert _count(demo, RedactionPlaceholder, placeholders) == 0
    # The history stays, unlinked and without the note's text.
    assert _count(demo, AuditEvent) == audit_rows
    assert _count(demo, Consent) == consent_rows
    assert request_timeline(demo, request_id) == []
    assert SECRET_NOTE not in repr(_snapshot(demo)["audit_events"])


def test_reset_gives_the_demo_client_its_credits_back(demo) -> None:
    """SCRUM-542: the account stays linked (analytics leaves it out by its user)
    and the append-only ledger gets one row."""
    policy, now = Policy(monthly=30, guest=3), datetime.now(UTC)
    demo_client = Subject.user(CLIENT.user_id)
    real = Subject.user(_real_user(demo, "client").id)
    for subject in (demo_client, demo_client, real):
        consume_credit(demo, subject, str(uuid.uuid4()), now=now, policy=policy)
    demo.commit()

    result = reset_demo(demo, PASSWORD)
    demo.commit()

    assert result.counts["credits given back"] == 2
    assert balance_of(demo, demo_client, now=now, policy=policy) == 30
    assert balance_of(demo, real, now=now, policy=policy) == 29
    assert reset_demo(demo, PASSWORD).counts["credits given back"] == 0


def test_reset_ends_every_demo_session_and_no_other(demo) -> None:
    """Deleting the refresh tokens alone would revive a logged-out session."""
    from fastapi.testclient import TestClient

    from app.db.session import get_db
    from app.main import app

    real = _real_user(demo, "client")
    headers = {}
    for name, user_id in (
        ("live", CLIENT.user_id),
        ("logged out", LAWYER_FIRST.user_id),
        ("real", real.id),
    ):
        user = demo.get(User, user_id)
        family = start_family(demo, user, get_settings()).family_id
        token = create_access_token(
            str(user.id),
            password_changed_at=user.password_changed_at,
            session_id=family,
        )
        headers[name] = {"Authorization": f"Bearer {token}"}
    revoke_all(demo, LAWYER_FIRST.user_id)
    demo.commit()

    app.dependency_overrides[get_db] = lambda: demo
    try:
        api = TestClient(app)

        def status() -> dict[str, int]:
            return {
                name: api.get("/auth/me", headers=value).status_code
                for name, value in headers.items()
            }

        assert status() == {"live": 200, "logged out": 401, "real": 200}
        reset_demo(demo, PASSWORD)
        demo.commit()
        assert status() == {"live": 401, "logged out": 401, "real": 200}
    finally:
        app.dependency_overrides.clear()
    assert _count(demo, RefreshToken, RefreshToken.user_id == real.id) == 1


def test_reset_deletes_only_the_guest_sessions_a_demo_account_claimed(demo) -> None:
    real = _real_user(demo, "client")
    now = datetime.now(UTC)
    sessions, chats = {}, {}
    for owner, user_id in (
        ("demo", CLIENT.user_id),
        ("real", real.id),
        ("nobody", None),
    ):
        token = TOKEN_PREFIX + uuid.uuid4().hex
        session = GuestSession(
            token_hash=hash_value(token),
            device_hash=uuid.uuid4().hex,
            expires_at=now + timedelta(hours=1),
        )
        demo.add(session)
        demo.flush()
        chat = Conversation(guest_session_id=session.id, type="qa")
        demo.add(chat)
        demo.flush()
        demo.add(Message(conversation_id=chat.id, sender="user", content="سؤال"))
        demo.flush()
        sessions[owner], chats[owner] = session.id, chat.id
        if user_id:
            moved = claim_guest_session(
                demo, token, user_id=user_id, idle=timedelta(minutes=30)
            )
            assert moved == [chat.id]
    demo.commit()

    result = reset_demo(demo, PASSWORD)
    demo.commit()

    assert result.counts["guest_sessions"] == 1
    for model, ids in ((GuestSession, sessions), (Conversation, chats)):
        left = set(demo.scalars(select(model.id).where(model.id.in_(ids.values()))))
        assert left == {ids["real"], ids["nobody"]}
    messages = Message.conversation_id.in_(chats.values())
    assert _count(demo, Message, messages) == 2


def test_reset_twice_and_the_demo_can_be_played_again(demo) -> None:
    _play_demo(demo)
    reset_demo(demo, PASSWORD)
    demo.commit()
    before = _snapshot(demo)
    result = reset_demo(demo, PASSWORD)
    assert not any(result.counts.values())
    assert _snapshot(demo) == before

    request, _ = _play_demo(demo)
    actions = [event.action for event, _ in request_timeline(demo, request.id)]
    # One of each: nothing left from the first run. (The test's transaction
    # gives every event the same time, so their order is not checked.)
    assert sorted(actions) == [
        "case.created",
        "case.notes_updated",
        "request.accepted",
        "request.created",
    ]


def test_reset_leaves_real_users_untouched(db) -> None:
    lawyer = _real_lawyer(db)
    client = _real_user(db, "client")
    _play(db, client.id, lawyer.id, lawyer.user_id)
    ensure_demo_accounts(db, PASSWORD)
    db.commit()
    before = _snapshot(db)

    _play_demo(db)
    reset_demo(db, PASSWORD)
    db.commit()
    after = _snapshot(db)
    for row in before["users"] + after["users"]:
        if row["id"] in DEMO_USER_IDS:  # the reset ends the demo sessions
            row["password_changed_at"] = None
    for name, rows in before.items():
        if name in ("audit_events", "consents", "llm_usage"):  # demo rows stay
            assert all(row in after[name] for row in rows), name
        else:
            assert after[name] == rows, name


def test_requests_with_a_real_person_are_kept_and_reported(demo, monkeypatch) -> None:
    # Sent before demo and real accounts were kept apart.
    monkeypatch.setattr(send_module, "same_side_as_client", lambda _id: true())
    # A real client wrote to a demo lawyer.
    client = _real_user(demo, "client")
    theirs, _ = _play(demo, client.id, LAWYER_FIRST.profile_id, LAWYER_FIRST.user_id)
    # A demo lawyer declined, then the demo client sent the same intake to a
    # real lawyer: only the first of the two requests is ours to delete.
    lawyer = _real_lawyer(demo)
    run = _intake(demo, CLIENT.user_id)
    declined = send_request(
        demo, run.id, LAWYER_SECOND.profile_id, actor_id=CLIENT.user_id
    )
    decline_request(demo, declined, "مشغول", actor_id=LAWYER_SECOND.user_id)
    sent = send_request(demo, run.id, lawyer.id, actor_id=CLIENT.user_id)
    demo.commit()
    kept, declined_id = {theirs.id, sent.id}, declined.id
    before = _snapshot(demo)

    result = reset_demo(demo, PASSWORD)
    demo.commit()

    assert result.kept_requests == 2
    after = _snapshot(demo)
    assert {r["id"] for r in after["requests"]} >= kept
    assert declined_id not in {r["id"] for r in after["requests"]}
    for name in ("requests", "cases", "workflows", "messages", "meetings"):
        gone = [r for r in before[name] if r not in after[name]]
        assert [r["id"] for r in gone] == (
            [declined_id] if name == "requests" else []
        ), name
    real_ids = {client.id, lawyer.user_id}
    for name in ("users", "conversations", "documents", "notifications"):
        for row in before[name]:
            if row.get("user_id", row.get("owner_id", row["id"])) in real_ids:
                assert row in after[name], name


def test_a_failure_in_the_middle_changes_nothing(demo) -> None:
    _, case = _play_demo(demo)
    # A real person's document on the demo case: not ours to delete, so the
    # reset must stop instead.
    real = _real_user(demo, "lawyer")
    demo.add(Document(owner_id=real.id, case_id=case.id, type="upload"))
    demo.commit()
    before = _snapshot(demo)
    with pytest.raises(IntegrityError):
        reset_demo(demo, PASSWORD)
    demo.rollback()
    assert _snapshot(demo) == before


# --- commands -----


@pytest.fixture(autouse=True)
def no_libpq_environment(monkeypatch):
    """The developer's own PG* variables must not change these tests."""
    for name in ("PGHOST", "PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def no_engine(monkeypatch):
    def refuse(url):
        raise AssertionError("connected to the database")

    monkeypatch.setattr(seed_module, "make_engine", refuse)
    monkeypatch.setattr(reset_module, "make_engine", refuse)


@pytest.fixture
def commands(db, monkeypatch):
    """The commands' own sessions run inside this test's transaction."""
    monkeypatch.setenv("DATABASE_URL", test_db_url)
    monkeypatch.setenv("DEMO_PASSWORD", PASSWORD)
    for module in (seed_module, reset_module):
        monkeypatch.setattr(module, "make_engine", lambda url: db.connection())
        monkeypatch.setattr(
            module,
            "Session",
            lambda bind: Session(bind=bind, join_transaction_mode="create_savepoint"),
        )
    return db


def test_the_development_seed_refuses_a_remote_database(
    monkeypatch, capsys, no_engine
) -> None:
    monkeypatch.setenv("DATABASE_URL", REMOTE)
    monkeypatch.setenv("ALLOW_DEV_SEED", "1")  # not enough for a remote one
    assert seed_module.main([]) == 2
    out = "".join(capsys.readouterr())
    assert "--demo" in out and "dpg-example.render.com" in out
    assert "s3cret-pw" not in out


@pytest.mark.parametrize("value", [None, "", "0", "true"])
def test_the_development_seed_needs_an_opt_in(
    monkeypatch, capsys, no_engine, value
) -> None:
    """A tunnel to a deployed database looks local."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:5433/tawkeel")
    if value is None:
        monkeypatch.delenv("ALLOW_DEV_SEED", raising=False)
    else:
        monkeypatch.setenv("ALLOW_DEV_SEED", value)
    assert seed_module.main([]) == 2
    captured = capsys.readouterr()
    assert "localhost/tawkeel" in captured.out
    assert "ALLOW_DEV_SEED=1" in captured.err and "tunnel" in captured.err


def test_the_development_seed_runs_when_allowed(commands, monkeypatch, capsys) -> None:
    monkeypatch.setenv("ALLOW_DEV_SEED", "1")
    assert seed_module.main([]) == 0
    assert "Seed finished" in capsys.readouterr().out


def _type(monkeypatch, answer: str | None) -> None:
    def typed(_prompt: str) -> str:
        if answer is None:
            raise EOFError  # no keyboard: a script or a scheduled job
        return answer

    monkeypatch.setattr("builtins.input", typed)


@pytest.mark.parametrize("answer", [None, "", "yes", "Tawkeel", "tawkeel2"])
def test_the_remote_reset_needs_the_name_typed(
    monkeypatch, capsys, no_engine, answer
) -> None:
    monkeypatch.setenv("DATABASE_URL", REMOTE)
    monkeypatch.setenv("DEMO_PASSWORD", PASSWORD)
    _type(monkeypatch, answer)
    assert reset_module.main(["--yes"]) == 2
    assert "does not match" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("url", "name"),
    [
        (REMOTE, "tawkeel"),
        ("postgresql://u:p@h/shown?dbname=opened", "opened"),
        ("postgresql://u:p@h", ""),
    ],
)
def test_the_name_to_type_is_the_database_that_opens(url, name) -> None:
    assert database_name(url) == name


def test_a_remote_url_without_a_name_is_refused(monkeypatch, no_engine) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@dpg-example.render.com")
    monkeypatch.setenv("DEMO_PASSWORD", PASSWORD)
    _type(monkeypatch, "")
    assert reset_module.main(["--yes"]) == 2


COMMANDS = [(seed_module, []), (seed_module, ["--demo"]), (reset_module, [])]


@pytest.mark.parametrize(("module", "argv"), COMMANDS)
def test_database_errors_show_only_their_class(
    monkeypatch, capsys, module, argv
) -> None:
    def fail(_url):
        raise OperationalError("SELECT s3cret-sql", {}, Exception("s3cret-pw"))

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost/t")
    monkeypatch.setenv("DEMO_PASSWORD", PASSWORD)
    monkeypatch.setenv("ALLOW_DEV_SEED", "1")
    monkeypatch.setattr(module, "make_engine", fail)
    assert module.main(argv) == 1
    captured = capsys.readouterr()
    assert "failed (OperationalError); nothing was changed" in captured.err
    assert "s3cret" not in captured.out + captured.err


@pytest.mark.parametrize(("module", "argv"), COMMANDS)
@pytest.mark.parametrize("url", ["not a url", "postgresql://u:p@h:s3cret/t"])
def test_a_bad_database_url_is_never_echoed(
    monkeypatch, capsys, no_engine, module, argv, url
) -> None:
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("DEMO_PASSWORD", PASSWORD)
    monkeypatch.setenv("ALLOW_DEV_SEED", "1")
    assert module.main(argv) == 2
    captured = capsys.readouterr()
    assert "not a valid URL" in captured.err
    assert "s3cret" not in captured.out + captured.err


def test_the_reset_needs_yes_on_a_remote_database(
    monkeypatch, capsys, no_engine
) -> None:
    monkeypatch.setenv("DATABASE_URL", REMOTE)
    monkeypatch.setenv("DEMO_PASSWORD", PASSWORD)
    assert reset_module.main([]) == 2
    assert "--yes" in capsys.readouterr().err
    _type(monkeypatch, "tawkeel")
    with pytest.raises(AssertionError, match="connected"):
        reset_module.main(["--yes"])


@pytest.mark.parametrize(
    "value", ["", "short-1", "Demo12345!", "aaaaaaaaaaaaaa", " padded-Password-1"]
)
def test_a_missing_weak_or_published_password_is_refused(
    monkeypatch, capsys, no_engine, value
) -> None:
    monkeypatch.setenv("DATABASE_URL", REMOTE)
    monkeypatch.setenv("DEMO_PASSWORD", value)
    with pytest.raises(DemoSetupError):
        demo_password()
    assert seed_module.main(["--demo"]) == 2
    assert reset_module.main(["--yes"]) == 2
    if value:
        assert value not in capsys.readouterr().err


def test_commands_seed_dry_run_and_reset(commands, capsys) -> None:
    assert seed_module.main(["--demo"]) == 0
    out = capsys.readouterr().out
    assert "4 new users" in out and PASSWORD not in out
    _play_demo(commands)

    before = _snapshot(commands)
    assert reset_module.main(["--dry-run"]) == 0
    assert "requests: 1" in capsys.readouterr().out
    assert _snapshot(commands) == before

    assert reset_module.main([]) == 0
    commands.expire_all()
    assert set(_demo_leftovers(commands).values()) == {0}


@pytest.mark.parametrize(
    ("url", "local"),
    [
        ("postgresql://u:p@localhost:5432/t", True),
        ("postgresql+psycopg://u:p@127.0.0.1/t", True),
        ("postgresql://u:p@[::1]/t", True),
        ("postgresql://u:p@db:5432/t", True),
        (REMOTE, False),
        ("postgresql://u:p@localhost.example.com/t", False),
        ("postgresql://u:p@localhost/t?host=dpg-example.render.com", False),
        ("postgresql://u:p@localhost/t?hostaddr=203.0.113.7", False),
        ("postgresql://u:p@localhost/t?service=production", False),
        ("postgresql://u:p@localhost/t?servicefile=/tmp/pg.conf", False),
        ("postgresql:///t?service=production", False),
    ],
)
def test_only_local_hosts_count_as_local(url, local) -> None:
    assert is_local_database(url) is local


def test_pghost_counts_when_the_url_names_no_host(monkeypatch) -> None:
    monkeypatch.setenv("PGHOST", "dpg-example.render.com")
    assert database_hosts("postgresql:///t") == ["dpg-example.render.com"]
    assert not is_local_database("postgresql:///t")


def test_pghostaddr_counts_even_when_the_url_names_a_host(monkeypatch) -> None:
    url = "postgresql://u:p@localhost/t"
    monkeypatch.setenv("PGHOSTADDR", "203.0.113.7")
    assert database_hosts(url) == ["localhost", "203.0.113.7"]
    assert not is_local_database(url)
    assert is_local_database(f"{url}?hostaddr=127.0.0.1")  # the URL wins
    monkeypatch.setenv("PGHOSTADDR", "127.0.0.1")
    assert is_local_database(url)


@pytest.mark.parametrize("name", ["PGSERVICE", "PGSERVICEFILE"])
def test_a_connection_service_is_never_local(
    monkeypatch, capsys, no_engine, name
) -> None:
    url = "postgresql://u:p@localhost/t"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("DEMO_PASSWORD", PASSWORD)
    monkeypatch.setenv(name, "production")
    assert not is_local_database(url)
    assert "service file" in describe_database(url)
    assert seed_module.main([]) == 2
    assert reset_module.main([]) == 2


def test_accounts_are_distinct_and_the_database_label_has_no_secret() -> None:
    assert len(set(DEMO_USER_IDS)) == len(DEMO_ACCOUNTS) == 4
    assert "admin" not in {account.role for account in DEMO_ACCOUNTS}
    assert "s3cret-pw" not in describe_database(REMOTE)
