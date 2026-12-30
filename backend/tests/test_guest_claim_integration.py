"""Moving a guest's chats into an account against PostgreSQL (SCRUM-544):
``POST /guest/claim``, and claim against deletion on real connections."""

import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from services.audit.actions import AuditAction
from services.guest.claim import claim_guest_session
from services.guest.cleanup import cleanup_guest_sessions
from services.guest.deletion import delete_guest_session_data
from services.guest.sessions import (
    GuestSessionEndedError,
    create_session,
    hash_value,
)
from services.legal.registry import CURRENT, GUEST_NOTICE
from services.rag import chat as chat_svc
from services.rag.presenter import AssistantReply, ReplyClaim, ReplyKind
from services.security.deletion import delete_user_personal_data
from sqlalchemy import create_engine, delete, event, func, inspect, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.auth.ai_rate_limit import AIRateLimiter
from app.auth.guest_abuse import (
    GuestAbuseLimiter,
    get_claim_failure_limiter,
    get_guest_abuse_limiter,
)
from app.auth.rate_limit import InMemoryRateLimiter, get_login_rate_limiter
from app.auth.security import create_access_token, hash_password
from app.client.router import get_answer_cache, get_chat_embedder, get_chat_provider
from app.core.config import get_settings
from app.db.models import (
    AuditEvent,
    Conversation,
    GuestSession,
    LlmUsage,
    Message,
    RedactionPlaceholder,
    User,
    Workflow,
)
from app.db.session import get_db
from app.guest.router import claim_guest_chats, get_captcha_verifier
from app.main import app

test_db_url = os.environ.get("TEST_DATABASE_URL")
if not test_db_url:
    if os.environ.get("CI"):
        pytest.fail("TEST_DATABASE_URL is required in CI but was not set.")
    pytest.skip(
        "TEST_DATABASE_URL is not set; skipping database integration tests.",
        allow_module_level=True,
    )

IDLE = timedelta(minutes=30)
GRACE = timedelta(minutes=5)
PASSWORD = "ExamplePassword123!"
PASSWORD_HASH = hash_password(PASSWORD)
SECRET = "اسمي سارة أحمد"


@pytest.fixture(scope="module")
def engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    columns = {c["name"] for c in inspect(engine).get_columns("guest_sessions")}
    if "claimed_at" not in columns:
        pytest.fail("guest_sessions.claimed_at missing; run alembic upgrade head")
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
    overrides = {
        get_db: lambda: db,
        get_guest_abuse_limiter: lambda: GuestAbuseLimiter(),
        get_claim_failure_limiter: lambda: AIRateLimiter(max_requests=1000),
        get_login_rate_limiter: lambda: InMemoryRateLimiter(),
        get_captcha_verifier: lambda: None,
        get_chat_provider: lambda: Mock(),
        get_chat_embedder: lambda: Mock(),
        get_answer_cache: lambda: None,
    }
    app.dependency_overrides.update(overrides)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
    for dependency in overrides:
        app.dependency_overrides.pop(dependency, None)


# --- builders -----


def _user(db: Session, role: str = "client") -> User:
    user = User(
        email=f"claim-{uuid.uuid4().hex[:10]}@example.com",
        role=role,
        password_hash=PASSWORD_HASH,
    )
    db.add(user)
    db.commit()
    return user


def _guest(db: Session, chats: int = 1) -> tuple[uuid.UUID, str, list[uuid.UUID]]:
    """(session id, token, conversation ids): each chat has a question, an
    answer and a redaction mapping; the session has one usage row."""
    session, token = create_session(
        db, device_id=f"device-{uuid.uuid4().hex}", ttl=timedelta(hours=24)
    )
    # now() is frozen in the ``db`` fixture: order the messages explicitly.
    asked = datetime(2026, 12, 1, 12, 0)
    conversations = []
    for _ in range(chats):
        conversation = Conversation(guest_session_id=session.id, type="qa")
        db.add(conversation)
        db.flush()
        conversations.append(conversation.id)
        for sender, content, created_at in (
            ("user", SECRET, asked),
            ("assistant", "ج", asked + timedelta(seconds=5)),
        ):
            db.add(
                Message(
                    conversation_id=conversation.id,
                    sender=sender,
                    content=content,
                    created_at=created_at,
                )
            )
        db.add(
            RedactionPlaceholder(
                scope_type="conversation",
                scope_id=conversation.id,
                entity_type="person",
                placeholder="[شخص_1]",
                original_value="sealed",
                lookup_key=uuid.uuid4().hex * 2,
            )
        )
    db.add(
        LlmUsage(
            guest_session_id=str(session.id),
            provider="mock",
            model="m",
            purpose="chat",
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            cost_usd_micros=3,
        )
    )
    db.commit()
    return session.id, token, conversations


def _jwt(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(str(user.id))}"}


def _claim(client: TestClient, user: User, token: str | None):
    headers = _jwt(user)
    if token is not None:
        headers["X-Guest-Token"] = token
    return client.post("/guest/claim", headers=headers)


def _owner(db: Session, conversation_id: uuid.UUID):
    return db.execute(
        select(Conversation.user_id, Conversation.guest_session_id).where(
            Conversation.id == conversation_id
        )
    ).one_or_none()


def _content(db: Session, conversation_id: uuid.UUID) -> tuple[int, int]:
    """(messages, redaction mappings) of a conversation."""
    return (
        db.scalar(
            select(func.count())
            .select_from(Message)
            .where(Message.conversation_id == conversation_id)
        ),
        db.scalar(
            select(func.count())
            .select_from(RedactionPlaceholder)
            .where(RedactionPlaceholder.scope_id == conversation_id)
        ),
    )


def _claim_events(db: Session, user: User) -> list[AuditEvent]:
    return list(
        db.scalars(
            select(AuditEvent).where(
                AuditEvent.actor_id == user.id,
                AuditEvent.action == AuditAction.GUEST_SESSION_CLAIMED.value,
            )
        )
    )


def _is_invalid(resp) -> bool:
    return (
        resp.status_code == 401
        and resp.json()["detail"]["code"] == "guest_session_invalid"
    )


# --- the move -----


def test_claim_after_sign_up_moves_every_chat(client, db) -> None:
    session_id, token, chats = _guest(db, chats=2)
    _, _, others = _guest(db)
    email = f"new-{uuid.uuid4().hex[:8]}@example.com"
    registered = client.post(
        "/auth/register",
        json={
            "email": email,
            "password": PASSWORD,
            "full_name": "سارة أحمد",
            "role": "client",
            "accept_terms": True,
            "accept_privacy": True,
            "terms_version": CURRENT["terms"],
            "privacy_version": CURRENT["privacy"],
        },
    )
    assert registered.status_code == 201, registered.text
    login = client.post("/auth/login", json={"email": email, "password": PASSWORD})
    jwt = {"Authorization": f"Bearer {login.json()['access_token']}"}

    resp = client.post("/guest/claim", headers={**jwt, "X-Guest-Token": token})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"conversations_moved": 2}
    user_id = uuid.UUID(registered.json()["id"])
    for conversation_id in chats:
        assert _owner(db, conversation_id) == (user_id, None)
        assert _content(db, conversation_id) == (2, 1)
    assert _owner(db, others[0]).user_id is None  # another guest's chat
    listed = client.get("/client/conversations", headers=jwt).json()
    assert {c["id"] for c in listed} == {str(c) for c in chats}


def test_claim_into_an_existing_account_keeps_its_chats(client, db) -> None:
    user = _user(db)
    mine = Conversation(user_id=user.id, type="qa")
    db.add(mine)
    db.commit()
    _, token, [moved] = _guest(db)

    assert _claim(client, user, token).json() == {"conversations_moved": 1}

    listed = client.get("/client/conversations", headers=_jwt(user)).json()
    assert {c["id"] for c in listed} == {str(mine.id), str(moved)}


def test_the_intake_can_start_from_the_moved_chat(client, db) -> None:
    user = _user(db)
    _, token, [conversation_id] = _guest(db)
    body = {"conversation_id": str(conversation_id)}
    refused = client.post("/client/intakes", json=body, headers=_jwt(user))
    assert refused.status_code == 403

    assert _claim(client, user, token).status_code == 200

    started = client.post("/client/intakes", json=body, headers=_jwt(user))
    assert started.status_code == 201, started.text
    workflow = db.scalar(
        select(Workflow).where(Workflow.conversation_id == conversation_id)
    )
    context = workflow.state["context"]
    assert context["source"] == "server"
    assert [m["content"] for m in context["messages"]] == [SECRET, "ج"]


def test_a_guest_without_chats_can_be_claimed(client, db) -> None:
    session_id, token, _ = _guest(db, chats=0)
    resp = _claim(client, _user(db), token)
    assert (resp.status_code, resp.json()) == (200, {"conversations_moved": 0})
    assert db.get(GuestSession, session_id).claimed_at is not None


def test_a_session_id_in_the_body_is_never_used(client, db) -> None:
    session_id, _, [conversation_id] = _guest(db)
    user = _user(db)
    resp = client.post(
        "/guest/claim",
        json={"session_id": str(session_id), "guest_session_id": str(session_id)},
        headers=_jwt(user),
    )
    assert _is_invalid(resp)
    assert _owner(db, conversation_id) == (None, session_id)


# --- afterwards -----


def test_the_guest_token_stops_working(client, db) -> None:
    _, token, [conversation_id] = _guest(db)
    assert _claim(client, _user(db), token).status_code == 200
    guest = {"Authorization": f"Bearer {token}"}
    for method, path in [
        ("GET", "/guest/session"),
        ("POST", "/guest/notice"),
        ("POST", "/guest/chat"),
        ("POST", "/guest/chat/stream"),
        ("GET", "/guest/conversations"),
        ("GET", f"/guest/conversations/{conversation_id}"),
    ]:
        assert _is_invalid(client.request(method, path, json={}, headers=guest)), path


def test_usage_stays_with_the_guest_session(client, db) -> None:
    session_id, token, _ = _guest(db)
    user = _user(db)
    assert _claim(client, user, token).status_code == 200
    usage = db.scalars(
        select(LlmUsage).where(LlmUsage.guest_session_id == str(session_id))
    ).all()
    assert [(u.user_id, u.total_tokens) for u in usage] == [(None, 15)]
    assert not db.scalars(select(LlmUsage).where(LlmUsage.user_id == user.id)).all()


def test_audit_event_has_ids_and_counts_only(client, db) -> None:
    session_id, token, chats = _guest(db, chats=2)
    user = _user(db)
    assert _claim(client, user, token).status_code == 200

    [recorded] = _claim_events(db, user)
    assert recorded.before is None
    assert recorded.after == {
        "guest_session_id": str(session_id),
        "conversation_ids": sorted(str(c) for c in chats),
        "conversations_moved": 2,
    }
    for secret in (token, hash_value(token), SECRET):
        assert secret not in str(recorded.after)


def test_an_answer_that_finishes_after_the_claim_lands_in_the_moved_chat(
    client, db
) -> None:
    session_id, token, [conversation_id] = _guest(db)
    user = _user(db)
    session = db.get(GuestSession, session_id)
    session.notice_version = CURRENT[GUEST_NOTICE]
    db.commit()

    async def claimed_meanwhile(*_args, **_kwargs):
        moved = claim_guest_session(db, token, user_id=user.id, idle=IDLE)
        db.commit()
        assert moved == [conversation_id]

    reply = AssistantReply(
        kind=ReplyKind.ANSWERED,
        claims=[ReplyClaim(text="شهران.", source_ids=[], supported=True)],
        citations=[],
    )
    with (
        patch.object(chat_svc, "answer_question", claimed_meanwhile),
        patch.object(chat_svc, "present_outcome", return_value=reply),
    ):
        resp = client.post(
            "/guest/chat",
            json={"question": "سؤال آخر", "conversation_id": str(conversation_id)},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 200, resp.text
    assert _owner(db, conversation_id) == (user.id, None)
    assert _content(db, conversation_id) == (4, 1)


# --- repeating it, and refusals -----


@pytest.mark.parametrize("path", ["/guest/chat", "/guest/chat/stream"])
def test_a_chat_created_right_after_the_claim_is_refused(client, db, path) -> None:
    """The claim lands after the request's session check, before its chat is saved."""
    session_id, token, [conversation_id] = _guest(db)
    db.get(GuestSession, session_id).notice_version = CURRENT[GUEST_NOTICE]
    db.commit()
    user = _user(db)

    def claimed_meanwhile(*_args) -> None:
        assert claim_guest_session(db, token, user_id=user.id, idle=IDLE)
        db.commit()

    answer = AsyncMock()
    with (
        patch("app.guest.router._chat_conversation", claimed_meanwhile),
        patch.object(chat_svc, "answer_question", answer),
    ):
        resp = client.post(
            path,
            json={"question": "ما هي مدة الإجازة السنوية؟"},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert _is_invalid(resp)
    assert resp.headers["WWW-Authenticate"] == "Bearer"
    answer.assert_not_called()
    orphans = select(Conversation.id).where(Conversation.guest_session_id == session_id)
    assert db.scalars(orphans).all() == []
    assert _owner(db, conversation_id) == (user.id, None)
    assert _content(db, conversation_id) == (2, 1)  # nothing added


def test_claiming_twice_is_harmless(client, db) -> None:
    session_id, token, [conversation_id] = _guest(db)
    user = _user(db)
    assert _claim(client, user, token).json() == {"conversations_moved": 1}
    claimed_at = db.get(GuestSession, session_id).claimed_at

    again = _claim(client, user, token)

    assert (again.status_code, again.json()) == (200, {"conversations_moved": 0})
    assert _owner(db, conversation_id) == (user.id, None)
    db.expire_all()
    assert db.get(GuestSession, session_id).claimed_at == claimed_at
    assert len(_claim_events(db, user)) == 1


@pytest.mark.parametrize("ended", ["expired", "idle"])
def test_repeating_works_after_the_session_ended(client, db, ended) -> None:
    """The time limits are for a first claim: a lost response can be retried."""
    session_id, token, [conversation_id] = _guest(db)
    user = _user(db)
    assert _claim(client, user, token).status_code == 200
    now = db.scalar(select(func.now()))
    session = db.get(GuestSession, session_id)
    if ended == "expired":
        session.expires_at = now
    else:
        session.last_active_at = now - timedelta(minutes=31)
    db.commit()

    again = _claim(client, user, token)

    assert (again.status_code, again.json()) == (200, {"conversations_moved": 0})
    assert _is_invalid(_claim(client, _user(db), token))  # still only for them
    assert _owner(db, conversation_id) == (user.id, None)
    assert len(_claim_events(db, user)) == 1


def test_repeating_picks_up_a_chat_a_late_request_added(client, db) -> None:
    session_id, token, _ = _guest(db)
    user = _user(db)
    assert _claim(client, user, token).status_code == 200
    late = Conversation(guest_session_id=session_id, type="qa")
    db.add(late)
    db.commit()

    assert _claim(client, user, token).json() == {"conversations_moved": 1}
    assert _owner(db, late.id) == (user.id, None)
    assert len(_claim_events(db, user)) == 2


def test_a_session_claimed_by_someone_else_is_the_same_401(client, db) -> None:
    session_id, token, [conversation_id] = _guest(db)
    first, second = _user(db), _user(db)
    assert _claim(client, first, token).status_code == 200
    late = Conversation(guest_session_id=session_id, type="qa")
    db.add(late)
    db.commit()

    assert _is_invalid(_claim(client, second, token))

    assert _owner(db, conversation_id) == (first.id, None)
    assert _owner(db, late.id) == (None, session_id)
    assert _claim_events(db, second) == []


def test_every_unusable_guest_token_gets_the_same_401(client, db) -> None:
    user = _user(db)
    now = db.scalar(select(func.now()))
    expired_id, expired, [expired_chat] = _guest(db)
    idle_id, idle, [idle_chat] = _guest(db)
    _, taken, _ = _guest(db)
    assert _claim(client, _user(db), taken).status_code == 200
    db.get(GuestSession, expired_id).expires_at = now
    db.get(GuestSession, idle_id).last_active_at = now - timedelta(minutes=31)
    db.commit()

    tokens = [
        expired,
        idle,
        taken,
        "gst_" + "A" * 43,  # unknown
        "gst_" + "x" * 500,
        idle[4:],  # no prefix
        create_access_token(str(user.id)),  # a user token
        "",
        None,
    ]
    responses = [_claim(client, user, token) for token in tokens]

    assert all(_is_invalid(r) for r in responses)
    assert len({r.text for r in responses}) == 1
    assert _owner(db, expired_chat) == (None, expired_id)
    assert _owner(db, idle_chat) == (None, idle_id)


UNKNOWN = "gst_" + "A" * 43


@pytest.fixture
def two_failures(client):
    """Two failed claims per user in 15 minutes; move time with ``clock[0]``."""
    clock = [1000.0]
    limiter = AIRateLimiter(max_requests=2, window_seconds=900, clock=lambda: clock[0])
    app.dependency_overrides[get_claim_failure_limiter] = lambda: limiter
    return clock


def test_failed_claims_of_one_user_are_limited(client, db, two_failures) -> None:
    """By account, from any IP; until then every failure is the same 401."""
    session_id, token, [conversation_id] = _guest(db)
    user = _user(db)
    assert _is_invalid(_claim(client, user, UNKNOWN))
    two_failures[0] += 300
    other_ip = TestClient(app, client=("203.0.113.9", 50000))
    assert _is_invalid(_claim(other_ip, user, None))

    blocked = [_claim(client, user, t) for t in (UNKNOWN, token)]

    for resp in blocked:  # a good token gets the same answer, and is not used up
        assert resp.status_code == 429
        assert resp.json()["detail"]["code"] == "rate_limited"
        assert resp.headers["Retry-After"] == "600"
    assert blocked[0].text == blocked[1].text
    assert _owner(db, conversation_id) == (None, session_id)

    two_failures[0] += 601  # blocked requests did not extend the window
    assert _claim(client, user, token).json() == {"conversations_moved": 1}


def test_other_users_on_the_same_ip_are_not_limited(client, db, two_failures) -> None:
    blocked = _user(db)
    for _ in range(3):
        last = _claim(client, blocked, UNKNOWN)
    assert last.status_code == 429
    _, token, _ = _guest(db)
    assert _claim(client, _user(db), token).status_code == 200


def test_only_failed_claims_count(client, db, two_failures) -> None:
    user = _user(db)
    _, token, _ = _guest(db)
    for _ in range(5):  # a claim and its repeats
        assert _claim(client, user, token).status_code == 200
    # Refused before the guest token is looked at.
    for _ in range(3):
        assert client.post("/guest/claim").status_code == 401
        assert _claim(client, _user(db, "lawyer"), token).status_code == 403
    for _ in range(2):
        assert _is_invalid(_claim(client, user, UNKNOWN))
    assert _claim(client, user, UNKNOWN).status_code == 429


def test_the_default_limit_comes_from_the_settings() -> None:
    limiter = get_claim_failure_limiter()
    assert (limiter.max_requests, limiter.window_seconds) == (20, 900)


def test_the_sessions_of_an_account_have_a_partial_index(engine) -> None:
    [index] = [
        i
        for i in inspect(engine).get_indexes("guest_sessions")
        if i["name"] == "ix_guest_sessions_claimed_by_user_id"
    ]
    assert index["column_names"] == ["claimed_by_user_id"]
    where = index["dialect_options"]["postgresql_where"]
    assert "claimed_by_user_id IS NOT NULL" in where


@pytest.mark.parametrize("role", ["lawyer", "admin"])
def test_lawyers_and_admins_are_403_and_the_session_survives(client, db, role) -> None:
    session_id, token, [conversation_id] = _guest(db)
    assert _claim(client, _user(db, role), token).status_code == 403
    assert _owner(db, conversation_id) == (None, session_id)
    guest = {"Authorization": f"Bearer {token}"}
    assert client.get("/guest/session", headers=guest).status_code == 200


def test_the_guest_token_alone_is_not_enough(client, db) -> None:
    session_id, token, [conversation_id] = _guest(db)
    for headers in (
        {"X-Guest-Token": token},
        {"X-Guest-Token": token, "Authorization": f"Bearer {token}"},
        {"X-Guest-Token": token, "Authorization": "Bearer not-a-jwt"},
    ):
        resp = client.post("/guest/claim", headers=headers)
        assert resp.status_code == 401
        # The user's 401, so the frontend can tell which credential failed.
        assert resp.json()["detail"] == "Could not validate credentials"
    assert _owner(db, conversation_id) == (None, session_id)


# --- deletion never reaches a moved chat -----


def test_deleting_the_session_keeps_the_moved_chats(client, db) -> None:
    session_id, token, chats = _guest(db, chats=2)
    user = _user(db)
    assert _claim(client, user, token).status_code == 200

    counts = delete_guest_session_data(session_id, db)
    db.commit()

    assert counts == {
        "guest_sessions": 1,
        "conversations": 0,
        "messages": 0,
        "redaction_placeholders": 0,
        "llm_usage_unlinked": 1,
        "credit_accounts_unlinked": 0,
    }
    for conversation_id in chats:
        assert _owner(db, conversation_id) == (user.id, None)
        assert _content(db, conversation_id) == (2, 1)
    assert _is_invalid(_claim(client, user, token))  # the row is gone


def test_the_cleanup_job_keeps_the_moved_chats(client, db) -> None:
    session_id, token, chats = _guest(db, chats=2)
    user = _user(db)
    assert _claim(client, user, token).status_code == 200
    now = db.scalar(select(func.now()))
    db.get(GuestSession, session_id).last_active_at = now - timedelta(hours=2)
    db.commit()

    cleanup_guest_sessions(db, idle=IDLE, grace=GRACE, batch_size=100)

    gone = db.scalar(select(GuestSession.id).where(GuestSession.id == session_id))
    assert gone is None
    for conversation_id in chats:
        assert _owner(db, conversation_id) == (user.id, None)
        assert _content(db, conversation_id) == (2, 1)


def test_deleting_the_account_deletes_moved_chats_and_the_session(client, db) -> None:
    session_id, token, [conversation_id] = _guest(db)
    user = _user(db)
    assert _claim(client, user, token).status_code == 200
    late = Conversation(guest_session_id=session_id, type="qa")
    db.add(late)
    db.commit()
    late_id = late.id

    result = delete_user_personal_data(db, user_id=user.id)
    db.commit()

    assert result.counts["guest_sessions"] == 1
    assert result.counts["conversations"] == 2
    assert _owner(db, conversation_id) is None and _owner(db, late_id) is None
    assert _content(db, conversation_id) == (0, 0)
    assert user.deleted_at is not None
    left = db.scalar(select(GuestSession.id).where(GuestSession.id == session_id))
    assert left is None


# --- two connections at once (committed rows) -----


class World:
    """Rows committed for real, removed afterwards."""

    def __init__(self, engine) -> None:
        self.factory = sessionmaker(bind=engine, expire_on_commit=False)
        self.users: list[uuid.UUID] = []
        self.sessions: list[uuid.UUID] = []
        self.chats: list[uuid.UUID] = []

    def user(self) -> User:
        with self.factory() as db:
            user = _user(db)
        self.users.append(user.id)
        return user

    def guest(self, chats: int = 3):
        with self.factory() as db:
            made = _guest(db, chats)
        self.sessions.append(made[0])
        self.chats += made[2]
        return made

    def remove(self) -> None:
        with self.factory() as db:
            for session_id in self.sessions:
                delete_guest_session_data(session_id, db)
            db.execute(
                delete(RedactionPlaceholder).where(
                    RedactionPlaceholder.scope_id.in_(self.chats)
                )
            )
            db.execute(delete(Conversation).where(Conversation.id.in_(self.chats)))
            db.execute(delete(AuditEvent).where(AuditEvent.actor_id.in_(self.users)))
            db.execute(delete(User).where(User.id.in_(self.users)))
            db.commit()


@pytest.fixture
def world(engine):
    made = World(engine)
    yield made
    made.remove()


def _claiming(token: str, user: User):
    return lambda db: claim_guest_session(db, token, user_id=user.id, idle=IDLE)


def _deleting(session_id: uuid.UUID):
    return lambda db: delete_guest_session_data(session_id, db)


def _transaction(world: World, work, before=None):
    """Run ``work`` on its own connection and commit; ``before(db)`` first."""
    with world.factory() as db:
        # A wait that is not a deadlock must fail the test, not hang it.
        db.execute(text("SET LOCAL lock_timeout = '20s'"))
        if before is not None:
            before(db)
        result = work(db)
        db.commit()
        return result


def _overlap(world: World, first, second):
    """Pause ``first`` after its first lock, just before it touches the
    conversations; start ``second`` and wait until PostgreSQL reports it blocked;
    then let ``first`` go on. With opposite lock orders this always deadlocks.
    Returns both results."""
    pid: list[int] = []
    started = threading.Event()

    def remember_pid(db: Session) -> None:
        pid.append(db.scalar(text("SELECT pg_backend_pid()")))
        started.set()

    with ThreadPoolExecutor(1) as pool, world.factory() as watcher:
        futures = []

        def run_second() -> None:
            futures.append(pool.submit(_transaction, world, second, remember_pid))
            assert started.wait(10)
            deadline = time.monotonic() + 10
            while not watcher.scalar(
                text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"),
                {"pid": pid[0]},
            ):
                watcher.rollback()
                assert not futures[0].done(), "second did not wait for first"
                assert time.monotonic() < deadline, "second never blocked"
                time.sleep(0.01)
            watcher.rollback()

        def pause(db: Session) -> None:
            @event.listens_for(db, "do_orm_execute")
            def at_conversations(state) -> None:
                mapper = state.bind_mapper
                if not futures and mapper and mapper.class_ is Conversation:
                    run_second()

            @event.listens_for(db, "before_flush")
            def at_new_conversation(db, *_args) -> None:
                if not futures and any(isinstance(o, Conversation) for o in db.new):
                    run_second()

        result = _transaction(world, first, pause)
        assert futures, "first never touched the conversations"
        return result, futures[0].result(timeout=30)


def test_claim_then_deletion_at_the_same_time(world) -> None:
    session_id, token, chats = world.guest()
    user = world.user()

    moved, counts = _overlap(world, _claiming(token, user), _deleting(session_id))

    assert set(moved) == set(chats)
    assert counts["guest_sessions"] == 1
    assert counts["conversations"] == counts["redaction_placeholders"] == 0
    with world.factory() as db:
        for conversation_id in chats:
            assert _owner(db, conversation_id) == (user.id, None)
            assert _content(db, conversation_id) == (2, 1)


def test_deletion_then_claim_at_the_same_time(world) -> None:
    session_id, token, chats = world.guest()
    user = world.user()

    counts, moved = _overlap(world, _deleting(session_id), _claiming(token, user))

    assert moved is None  # the endpoint's 401
    assert counts["conversations"] == counts["redaction_placeholders"] == len(chats)
    with world.factory() as db:
        for conversation_id in chats:
            assert _owner(db, conversation_id) is None
            assert _content(db, conversation_id) == (0, 0)
        assert _claim_events(db, user) == []


def test_claim_and_deletion_racing_freely_never_deadlock(world) -> None:
    """No pauses: whoever wins, nothing fails and no chat is half deleted."""
    user = world.user()
    with ThreadPoolExecutor(2) as pool, world.factory() as db:
        for turn in range(30):
            session_id, token, chats = world.guest()
            barrier = threading.Barrier(2)
            work = [_claiming(token, user), _deleting(session_id)]
            if turn % 2:
                work.reverse()
            futures = [
                pool.submit(_transaction, world, one, lambda _db, b=barrier: b.wait(10))
                for one in work
            ]
            results = [f.result(timeout=30) for f in futures]  # raises on deadlock
            if turn % 2:
                results.reverse()
            moved, counts = results
            kept = moved is not None
            assert counts["conversations"] == (0 if kept else len(chats))
            for conversation_id in chats:
                owner = _owner(db, conversation_id)
                assert owner == ((user.id, None) if kept else None)
                assert _content(db, conversation_id) == ((2, 1) if kept else (0, 0))
            db.rollback()


def test_two_users_claiming_at_once_only_one_gets_it(world) -> None:
    _, token, chats = world.guest()
    winner, loser = world.user(), world.user()

    moved, refused = _overlap(world, _claiming(token, winner), _claiming(token, loser))

    assert set(moved) == set(chats)
    assert refused is None
    with world.factory() as db:
        assert {_owner(db, c) for c in chats} == {(winner.id, None)}


def _asking(session_id: uuid.UUID):
    """What ``ask`` does before the model call, for a new guest chat."""
    return lambda db: chat_svc._start(db, None, None, "س", session_id)


def test_a_new_chat_during_the_claim_waits_and_is_refused(world) -> None:
    session_id, token, chats = world.guest()
    user = world.user()

    with pytest.raises(GuestSessionEndedError):
        _overlap(world, _claiming(token, user), _asking(session_id))

    with world.factory() as db:
        assert {_owner(db, c) for c in chats} == {(user.id, None)}
        left = select(Conversation).where(Conversation.guest_session_id == session_id)
        assert db.scalars(left).all() == []


def test_a_claim_during_a_new_chat_waits_and_moves_it(world) -> None:
    session_id, token, chats = world.guest()
    user = world.user()

    (new_id, _, _), moved = _overlap(world, _asking(session_id), _claiming(token, user))
    world.chats.append(new_id)

    assert set(moved) == {*chats, new_id}
    with world.factory() as db:
        assert _owner(db, new_id) == (user.id, None)
        assert _content(db, new_id) == (1, 0)


def test_claim_and_account_deletion_at_the_same_time(world) -> None:
    """The claim waits for the deletion, then moves nothing into the tombstone."""
    session_id, token, [conversation_id] = world.guest(chats=1)
    user = world.user()

    _, moved = _overlap(
        world,
        lambda db: delete_user_personal_data(db, user_id=user.id),
        _claiming(token, user),
    )

    assert moved is None
    with world.factory() as db:
        assert _owner(db, conversation_id) == (None, session_id)


# --- the same races over HTTP, all requests on one event loop -----


@pytest.fixture
def live(world):
    """The app with a real connection per request, as in production."""

    def get_live_db():
        with world.factory() as db:
            # A hang must fail the test. SET, not SET LOCAL: for every transaction.
            db.execute(text("SET lock_timeout = '10s'"))
            db.commit()
            try:
                yield db
            finally:
                db.rollback()
                db.execute(text("RESET lock_timeout"))
                db.commit()

    overrides = {
        get_db: get_live_db,
        get_guest_abuse_limiter: lambda: GuestAbuseLimiter(),
        get_claim_failure_limiter: lambda: AIRateLimiter(max_requests=1000),
        get_chat_provider: lambda: Mock(),
        get_chat_embedder: lambda: Mock(),
        get_answer_cache: lambda: None,
    }
    app.dependency_overrides.update(overrides)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
    for dependency in overrides:
        app.dependency_overrides.pop(dependency, None)


def _ready_guest(world: World):
    """A guest who accepted the notice."""
    session_id, token, chats = world.guest(chats=1)
    with world.factory() as db:
        db.get(GuestSession, session_id).notice_version = CURRENT[GUEST_NOTICE]
        db.commit()
    return session_id, token, chats


def _new_chat(client: TestClient, path: str, token: str):
    return client.post(
        path,
        json={"question": "ما هي مدة الإجازة السنوية؟"},
        headers={"Authorization": f"Bearer {token}"},
    )


def _wait_until_blocked(world: World, count: int) -> None:
    """Until PostgreSQL reports ``count`` connections waiting for a lock."""
    blocked = text(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
        " AND cardinality(pg_blocking_pids(pid)) > 0"
    )
    deadline = time.monotonic() + 5
    with world.factory() as db:
        while db.scalar(blocked) < count:
            db.rollback()
            assert time.monotonic() < deadline, f"never saw {count} blocked"
            time.sleep(0.01)


def _is_unlocked(world: World, session_id: uuid.UUID) -> bool:
    with world.factory() as db:
        row = select(GuestSession.id).where(GuestSession.id == session_id)
        return db.scalar(row.with_for_update(skip_locked=True)) is not None


@pytest.mark.parametrize("path", ["/guest/chat", "/guest/chat/stream"])
def test_a_claims_b_claims_then_a_new_chat(world, live, path) -> None:
    """A holds the row, B's claim waits for it, then a new chat waits for both.
    The event loop keeps serving meanwhile, and nobody hangs or gets a 500."""
    session_id, token, chats = _ready_guest(world)
    a, b = world.user(), world.user()
    answer = AsyncMock()
    with (
        patch.object(chat_svc, "answer_question", answer),
        ThreadPoolExecutor(3) as pool,
        world.factory() as first,
    ):
        assert claim_guest_session(first, token, user_id=a.id, idle=IDLE) == chats
        claim_b = pool.submit(_claim, live, b, token)
        _wait_until_blocked(world, 1)
        chat = pool.submit(_new_chat, live, path, token)
        _wait_until_blocked(world, 2)
        served = pool.submit(live.get, "/openapi.json").result(timeout=2)
        first.commit()
        refused = [claim_b.result(timeout=8), chat.result(timeout=8)]

    assert served.status_code == 200
    assert all(_is_invalid(resp) for resp in refused), [r.text for r in refused]
    answer.assert_not_called()
    with world.factory() as db:
        assert _owner(db, chats[0]) == (a.id, None)
        left = select(Conversation).where(Conversation.guest_session_id == session_id)
        assert db.scalars(left).all() == []


def test_a_session_locked_for_too_long_is_a_retryable_503(world, live) -> None:
    session_id, token, chats = _ready_guest(world)
    paths = ["/guest/chat", "/guest/chat/stream"]
    answer = AsyncMock()
    with (
        patch.object(chat_svc, "answer_question", answer),
        ThreadPoolExecutor(2) as pool,
        world.factory() as holder,
    ):
        holder.scalar(
            select(GuestSession.id)
            .where(GuestSession.id == session_id)
            .with_for_update()
        )
        asked = [pool.submit(_new_chat, live, path, token) for path in paths]
        responses = [future.result(timeout=9) for future in asked]

    for resp in responses:
        assert resp.status_code == 503, resp.text
        assert resp.json()["detail"]["code"] == "guest_session_busy"
        assert resp.json()["detail"]["retryable"] is True
        assert resp.headers["Retry-After"] == "1"
    answer.assert_not_called()
    with world.factory() as db:  # nothing saved, and the session still works
        owned = select(Conversation.id).where(
            Conversation.guest_session_id == session_id
        )
        assert db.scalars(owned).all() == chats


def test_a_refused_claim_releases_the_session_before_its_401(world) -> None:
    session_id, token, _ = world.guest(chats=1)
    a, b = world.user(), world.user()
    _transaction(world, _claiming(token, a))

    with world.factory() as db:  # still open, as while the 401 is being sent
        with pytest.raises(HTTPException) as refused:
            claim_guest_chats(
                x_guest_token=token,
                db=db,
                current_user=db.get(User, b.id),
                settings=get_settings(),
                failures=AIRateLimiter(),
            )
        assert refused.value.status_code == 401
        assert _is_unlocked(world, session_id)


def test_a_refused_chat_releases_the_session_at_once(world) -> None:
    session_id, token, _ = world.guest(chats=1)
    user = world.user()
    kept: list[bool] = []

    def refused_chat(db: Session) -> None:
        with pytest.raises(GuestSessionEndedError):
            _asking(session_id)(db)
        kept.append(_is_unlocked(world, session_id))

    _overlap(world, _claiming(token, user), refused_chat)
    assert kept == [True]
