"""Guest sessions, guest chat and isolation against PostgreSQL (SCRUM-538)."""

import json
import os
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest
from api_routes import MOUNTS, api_operations
from fastapi.testclient import TestClient
from services.guest.deletion import delete_guest_session_data
from services.guest.sessions import hash_value
from services.legal.registry import (
    CURRENT,
    DRAFT_PENDING_LEGAL_REVIEW,
    GUEST_NOTICE,
    get_text,
)
from services.llm import fallback
from services.llm.redaction.scope import current_scope
from services.rag import chat as chat_svc
from services.rag.presenter import AssistantReply, ReplyClaim, ReplyKind
from services.security.captcha import CaptchaResult, CaptchaVerificationError
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.guest_abuse import GuestAbuseLimiter, get_guest_abuse_limiter
from app.auth.security import create_access_token, hash_password
from app.client.router import get_answer_cache, get_chat_embedder, get_chat_provider
from app.db.models import (
    Conversation,
    CreditAccount,
    CreditLedger,
    GuestSession,
    LlmUsage,
    Message,
    RedactionPlaceholder,
    User,
)
from app.db.session import get_db
from app.guest.router import get_captcha_verifier
from app.main import app

test_db_url = os.environ.get("TEST_DATABASE_URL")
if not test_db_url:
    if os.environ.get("CI"):
        pytest.fail("TEST_DATABASE_URL is required in CI but was not set.")
    pytest.skip(
        "TEST_DATABASE_URL is not set; skipping database integration tests.",
        allow_module_level=True,
    )

QUESTION = "ما مهلة الإخطار قبل إنهاء عقد العمل؟"


def answered() -> AssistantReply:
    return AssistantReply(
        kind=ReplyKind.ANSWERED,
        claims=[ReplyClaim(text="مهلة الإخطار شهران.", source_ids=[], supported=True)],
        citations=[],
    )


@pytest.fixture(scope="module")
def engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    if "guest_sessions" not in inspect(engine).get_table_names():
        pytest.fail("guest_sessions does not exist; run alembic upgrade head")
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
    app.dependency_overrides[get_guest_abuse_limiter] = lambda: GuestAbuseLimiter()
    app.dependency_overrides[get_captcha_verifier] = lambda: None
    app.dependency_overrides[get_chat_provider] = lambda: Mock()
    app.dependency_overrides[get_chat_embedder] = lambda: Mock()
    app.dependency_overrides[get_answer_cache] = lambda: None
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
    for dependency in (
        get_db,
        get_guest_abuse_limiter,
        get_captcha_verifier,
        get_chat_provider,
        get_chat_embedder,
        get_answer_cache,
    ):
        app.dependency_overrides.pop(dependency, None)


def _start(client: TestClient, device: str | None = None) -> str:
    resp = client.post(
        "/guest/session", json={"device_id": device or f"device-{uuid.uuid4().hex}"}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["guest_token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _accept(client: TestClient, token: str) -> None:
    resp = client.post(
        "/guest/notice", json={"version": CURRENT[GUEST_NOTICE]}, headers=_auth(token)
    )
    assert resp.status_code == 200, resp.text


def _session(db: Session, token: str) -> GuestSession:
    return db.scalar(
        select(GuestSession).where(GuestSession.token_hash == hash_value(token))
    )


def _ask(client: TestClient, token: str, **body):
    with (
        patch.object(chat_svc, "answer_question", Mock(return_value=_noop())),
        patch.object(chat_svc, "present_outcome", return_value=answered()),
    ):
        return client.post(
            "/guest/chat", json={"question": QUESTION, **body}, headers=_auth(token)
        )


async def _noop():
    return None


# --- starting a session -----


def test_start_session_runs_turnstile_and_rate_limits(client, db) -> None:
    class FakeVerifier:
        def verify(self, token, *, remote_ip=None):
            if token != "good-turnstile-token":
                raise CaptchaVerificationError("not passed")
            return CaptchaResult(success=True)

    app.dependency_overrides[get_captcha_verifier] = lambda: FakeVerifier()
    limiter = GuestAbuseLimiter(session_ip_limit=10, session_device_limit=2)
    app.dependency_overrides[get_guest_abuse_limiter] = lambda: limiter
    body = {"device_id": "device-12345678", "captcha_token": "good-turnstile-token"}

    bad = client.post("/guest/session", json={**body, "captcha_token": "bot"})
    assert bad.status_code == 403
    assert bad.json()["detail"]["code"] == "captcha_failed"

    ok = client.post("/guest/session", json=body)
    assert ok.status_code == 201
    assert ok.headers["Cache-Control"] == "no-store"
    data = ok.json()
    token = data["guest_token"]
    assert token.startswith("gst_") and len(token) >= 40
    assert data["token_type"] == "bearer"
    assert data["expires_in"] == 86400
    assert data["idle_timeout_seconds"] == 30 * 60
    assert data["notice"] == {"version": CURRENT[GUEST_NOTICE], "accepted": False}

    stored = _session(db, token)
    assert stored is not None
    assert stored.token_hash == hash_value(token) and token not in stored.token_hash
    assert stored.device_hash == hash_value("device-12345678")
    assert stored.expires_at - stored.created_at == timedelta(hours=24)

    # Third start from this device: the SCRUM-491 device limit (2) applies.
    limited = client.post("/guest/session", json=body)
    assert limited.status_code == 429
    assert limited.json()["detail"]["code"] == "rate_limited"
    assert "Retry-After" in limited.headers


def test_start_session_rejects_unknown_fields(client) -> None:
    resp = client.post(
        "/guest/session", json={"device_id": "device-12345678", "role": "admin"}
    )
    assert resp.status_code == 422
    [error] = resp.json()["detail"]
    assert (error["type"], error["loc"]) == ("extra_forbidden", ["body", "role"])


def test_each_session_gets_a_different_token(client) -> None:
    device = "device-same-browser"
    assert _start(client, device) != _start(client, device)


# --- the notice -----


def test_question_is_refused_before_the_notice_is_accepted(client, db) -> None:
    token = _start(client)
    with patch.object(chat_svc, "answer_question") as answer:
        resp = client.post(
            "/guest/chat", json={"question": QUESTION}, headers=_auth(token)
        )
        stream = client.post(
            "/guest/chat/stream", json={"question": QUESTION}, headers=_auth(token)
        )

    for refused in (resp, stream):
        assert refused.status_code == 403
        assert refused.json()["detail"]["code"] == "notice_required"
        assert refused.json()["detail"]["version"] == CURRENT[GUEST_NOTICE]
    answer.assert_not_called()
    session = _session(db, token)
    assert not db.scalars(
        select(Conversation).where(Conversation.guest_session_id == session.id)
    ).all()


def test_accepting_the_notice_stores_version_time_and_text_hash(client, db) -> None:
    token = _start(client)
    _accept(client, token)

    session = _session(db, token)
    db.refresh(session)
    assert session.notice_version == CURRENT[GUEST_NOTICE]
    assert session.notice_sha256 == get_text(GUEST_NOTICE).sha256
    assert session.notice_accepted_at is not None
    status = client.get("/guest/session", headers=_auth(token)).json()
    assert status["notice"]["accepted"] is True


def test_an_old_notice_version_is_409(client) -> None:
    token = _start(client)
    resp = client.post(
        "/guest/notice",
        json={"version": "guest-notice-2020-01-v1"},
        headers=_auth(token),
    )
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "code": "stale_version",
        "versions": {GUEST_NOTICE: CURRENT[GUEST_NOTICE]},
    }


def test_guest_notice_is_served_and_flagged_as_a_draft(client) -> None:
    resp = client.get("/legal/guest_notice")
    assert resp.status_code == 200
    assert resp.json()["version"] == CURRENT[GUEST_NOTICE]
    assert "DRAFT" in resp.json()["text"]
    assert GUEST_NOTICE in DRAFT_PENDING_LEGAL_REVIEW


# --- asking -----


def test_guest_asks_through_the_shared_chat_path_after_accepting(client, db) -> None:
    token = _start(client)
    _accept(client, token)
    scopes = []

    async def fake_answer(*_args, **_kwargs):
        scopes.append(current_scope())

    with (
        patch.object(chat_svc, "answer_question", fake_answer),
        patch.object(chat_svc, "present_outcome", return_value=answered()),
    ):
        resp = client.post(
            "/guest/chat", json={"question": QUESTION}, headers=_auth(token)
        )
        assert resp.status_code == 200, resp.text
        conversation_id = uuid.UUID(resp.json()["conversation_id"])
        again = client.post(
            "/guest/chat",
            json={
                "question": "وماذا لو لم يُخطرني؟",
                "conversation_id": str(conversation_id),
            },
            headers=_auth(token),
        )
    assert again.status_code == 200
    assert resp.json()["reply"]["kind"] == "answered"

    session = _session(db, token)
    conversation = db.get(Conversation, conversation_id)
    assert conversation.guest_session_id == session.id
    assert conversation.user_id is None
    assert conversation.type == "qa"
    senders = db.scalars(
        select(Message.sender)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at)
    ).all()
    assert senders.count("user") == 2 and senders.count("assistant") == 2
    # SCRUM-532: the model ran inside this conversation's redaction scope.
    assert {(s.scope_type, s.scope_id) for s in scopes} == {
        ("conversation", conversation_id)
    }


def test_guest_stream_uses_the_same_path(client, db) -> None:
    token = _start(client)
    _accept(client, token)
    with (
        patch.object(chat_svc, "answer_question", Mock(return_value=_noop())),
        patch.object(chat_svc, "present_outcome", return_value=answered()),
    ):
        resp = client.post(
            "/guest/chat/stream", json={"question": QUESTION}, headers=_auth(token)
        )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/x-ndjson")
    lines = [line for line in resp.text.splitlines() if line]
    assert '"type": "started"' in lines[0]
    assert '"type": "reply"' in lines[-1]


@pytest.mark.parametrize("stream", [False, True], ids=["chat", "stream"])
def test_guest_is_told_when_the_local_model_answered(client, stream) -> None:
    async def local_answer(*_args, **_kwargs):
        fallback._mark_degraded()  # what FallbackProvider does (SCRUM-487)

    token = _start(client)
    _accept(client, token)
    with (
        patch.object(chat_svc, "answer_question", local_answer),
        patch.object(chat_svc, "present_outcome", return_value=answered()),
    ):
        resp = client.post(
            "/guest/chat/stream" if stream else "/guest/chat",
            json={"question": QUESTION},
            headers=_auth(token),
        )
    assert resp.status_code == 200, resp.text
    body = json.loads(resp.text.strip().splitlines()[-1])
    assert (body["degraded"], body["notice_ar"]) == (True, fallback.NOTICE_AR)
    assert body["credits_remaining"] == 2  # a degraded answer is an answer


# --- free questions (SCRUM-542) -----

CHAT_PATHS = ("/guest/chat", "/guest/chat/stream")


def _question(client, token, path="/guest/chat", reply=None, key=None, **body):
    """Ask with the model step faked; ``reply`` is what it answers."""
    headers = _auth(token) | ({"Idempotency-Key": key} if key else {})
    with (
        patch.object(chat_svc, "answer_question", new_callable=AsyncMock) as model,
        patch.object(chat_svc, "present_outcome", return_value=reply or answered()),
    ):
        resp = client.post(path, json={"question": QUESTION, **body}, headers=headers)
    return resp, model


def _left(resp) -> int | None:
    return json.loads(resp.text.strip().splitlines()[-1])["credits_remaining"]


def _reasons(db: Session, token: str) -> list[str]:
    return sorted(
        db.scalars(
            select(CreditLedger.reason)
            .join(CreditAccount)
            .where(CreditAccount.guest_session_id == str(_session(db, token).id))
        )
    )


@pytest.mark.parametrize("path", CHAT_PATHS)
def test_a_guest_runs_out_after_three_and_must_log_in(client, db, path) -> None:
    token, other = _start(client), _start(client)
    for t in (token, other):
        _accept(client, t)
    for left in (2, 1, 0):
        resp, _ = _question(client, token, path)
        assert resp.status_code == 200, resp.text
        assert _left(resp) == left
    saved = len(client.get("/guest/conversations", headers=_auth(token)).json())

    resp, model = _question(client, token, path)
    assert resp.status_code == 402
    assert resp.headers["content-type"] == "application/json"  # not a stream
    detail = resp.json()["detail"]
    assert detail["code"] == "credits_exhausted"
    assert (detail["login_required"], detail["resets_at"]) == (True, None)
    # Refused before the model, and the question is not saved.
    model.assert_not_called()
    conversations = client.get("/guest/conversations", headers=_auth(token)).json()
    assert len(conversations) == saved == 3
    assert _reasons(db, token) == ["guest_grant"] + ["question"] * 3
    # Another guest has their own three.
    assert _left(_question(client, other, path)[0]) == 2


@pytest.mark.parametrize("path", CHAT_PATHS)
def test_a_guest_question_without_an_answer_is_given_back(client, db, path) -> None:
    token = _start(client)
    _accept(client, token)
    failed = AssistantReply(kind=ReplyKind.ANSWER_FAILED, claims=[], citations=[])
    resp, _ = _question(client, token, path, reply=failed)
    assert resp.status_code == 200, resp.text
    assert _left(resp) == 3
    assert _reasons(db, token) == ["guest_grant", "question", "refund"]


def test_a_guest_replay_is_charged_once(client, db) -> None:
    token, key = _start(client), str(uuid.uuid4())
    _accept(client, token)
    assert _question(client, token, key=key)[0].status_code == 200
    resp, model = _question(client, token, key=key)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "duplicate_request"
    model.assert_not_called()
    assert _reasons(db, token) == ["guest_grant", "question"]


def test_a_refused_guest_question_costs_nothing(client, db) -> None:
    """No notice yet, or another session's conversation: no charge."""
    token, other = _start(client), _start(client)
    assert _question(client, token)[0].status_code == 403
    for t in (token, other):
        _accept(client, t)
    theirs = _question(client, other)[0].json()["conversation_id"]
    resp, _ = _question(client, token, conversation_id=theirs)
    assert resp.status_code == 404
    assert _reasons(db, token) == []


# --- isolation -----


def test_guest_a_cannot_read_or_continue_guest_bs_conversation(client, db) -> None:
    token_a, token_b = _start(client), _start(client)
    _accept(client, token_a)
    _accept(client, token_b)
    conversation_a = _ask(client, token_a).json()["conversation_id"]

    assert (
        client.get(
            f"/guest/conversations/{conversation_a}", headers=_auth(token_b)
        ).status_code
        == 404
    )
    assert client.get("/guest/conversations", headers=_auth(token_b)).json() == []
    with patch.object(chat_svc, "answer_question") as answer:
        hijack = client.post(
            "/guest/chat",
            json={"question": QUESTION, "conversation_id": conversation_a},
            headers=_auth(token_b),
        )
    assert hijack.status_code == 404
    answer.assert_not_called()

    own = client.get("/guest/conversations", headers=_auth(token_a)).json()
    assert [c["id"] for c in own] == [conversation_a]
    assert (
        client.get(
            f"/guest/conversations/{conversation_a}", headers=_auth(token_a)
        ).json()["id"]
        == conversation_a
    )


# Routes that need no credential at all.
PUBLIC = {
    ("POST", "/auth/register"),
    ("POST", "/auth/login"),
    ("POST", "/auth/refresh"),
    ("POST", "/auth/forgot-password"),
    ("POST", "/auth/resend-verification"),
    ("POST", "/auth/verify-email"),
    ("POST", "/auth/reset-password"),
    ("GET", "/legal/{doc}"),
    ("GET", "/legal/{doc}/{version}"),
    ("GET", "/health"),
    ("GET", "/health/ready"),
    ("HEAD", "/health/ready"),
    ("POST", "/guest/session"),
}


def _user_routes() -> list[tuple[str, str]]:
    """Every documented route outside /guest that is not public. Read from the
    OpenAPI schema: included routers are not flattened into ``app.routes``."""
    return [
        (method, path)
        for method, path in api_operations()
        if not path.startswith("/guest/") and (method, path) not in PUBLIC
    ]


def _concrete(path: str) -> str:
    parts = []
    for part in path.split("/"):
        if part.startswith("{"):
            part = str(uuid.uuid4())
        parts.append(part)
    return "/".join(parts)


def test_every_user_route_rejects_a_guest_token(client) -> None:
    token = _start(client)
    _accept(client, token)
    routes = _user_routes()
    # Sanity: the scan really covers the user-only areas (49 routes today).
    assert len(routes) >= 40
    paths = {path for _method, path in routes}
    for expected in ("/auth/me", "/client/chat", "/client/requests", "/me/consents"):
        assert expected in paths
    assert any(p.startswith("/client/intakes") for p in paths)
    assert any(p.startswith("/client/cases") for p in paths)
    assert any(p.startswith("/lawyer/") for p in paths)
    assert any(p.startswith("/admin/") for p in paths)

    accepted = []
    for mount in MOUNTS:
        for method, path in routes:
            resp = client.request(
                method, mount + _concrete(path), json={}, headers=_auth(token)
            )
            if resp.status_code not in (401, 403):
                accepted.append((method, mount + path, resp.status_code))
    assert accepted == []


def test_guest_routes_reject_a_user_token(client, db) -> None:
    user = User(
        email=f"u-{uuid.uuid4().hex[:8]}@example.com",
        role="client",
        password_hash=hash_password("Password123!"),
    )
    db.add(user)
    db.commit()
    user_token = create_access_token(str(user.id))
    for method, path in [
        ("GET", "/guest/session"),
        ("POST", "/guest/notice"),
        ("POST", "/guest/chat"),
        ("POST", "/guest/chat/stream"),
        ("GET", "/guest/conversations"),
    ]:
        resp = client.request(method, path, json={}, headers=_auth(user_token))
        assert resp.status_code == 401, (method, path)


def test_users_conversation_list_never_includes_guest_conversations(client, db) -> None:
    user = User(
        email=f"u-{uuid.uuid4().hex[:8]}@example.com",
        role="client",
        password_hash=hash_password("Password123!"),
    )
    db.add(user)
    db.commit()
    mine = Conversation(user_id=user.id, type="qa")
    db.add(mine)
    db.commit()
    token = _start(client)
    _accept(client, token)
    _ask(client, token)

    resp = client.get(
        "/client/conversations", headers=_auth(create_access_token(str(user.id)))
    )
    assert resp.status_code == 200
    assert [c["id"] for c in resp.json()] == [str(mine.id)]
    guest_conversation = db.scalar(
        select(Conversation).where(
            Conversation.guest_session_id == _session(db, token).id
        )
    )
    other = client.get(
        f"/client/conversations/{guest_conversation.id}",
        headers=_auth(create_access_token(str(user.id))),
    )
    assert other.status_code == 403


def test_a_conversation_has_exactly_one_owner(db) -> None:
    db.add(Conversation(type="qa"))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


# --- expiry and activity -----


def _expect_401(client, token: str | None) -> None:
    headers = _auth(token) if token is not None else {}
    resp = client.get("/guest/session", headers=headers)
    assert resp.status_code == 401
    assert resp.json()["detail"]["code"] == "guest_session_invalid"
    assert resp.headers["WWW-Authenticate"] == "Bearer"


def test_expired_unknown_tampered_and_idle_sessions_are_rejected(client, db) -> None:
    expired, idle, valid = _start(client), _start(client), _start(client)
    now = db.scalar(select(func.now()))
    _session(db, expired).expires_at = now - timedelta(seconds=1)
    _session(db, idle).last_active_at = now - timedelta(minutes=31)
    db.commit()

    _expect_401(client, expired)
    _expect_401(client, idle)
    _expect_401(client, "gst_" + "A" * 43)  # unknown
    _expect_401(client, valid[:-1] + ("A" if valid[-1] != "A" else "B"))  # tampered
    _expect_401(client, valid[4:])  # no prefix
    _expect_401(client, "gst_" + "x" * 500)  # absurd length
    _expect_401(client, None)  # no header
    assert client.get("/guest/session", headers=_auth(valid)).status_code == 200


def test_last_active_at_is_updated_but_not_on_every_call(client, db) -> None:
    token = _start(client)
    session = _session(db, token)
    # now() is frozen here: the fixture is one outer transaction.
    now = db.scalar(select(func.now()))
    session.last_active_at = now - timedelta(minutes=5)
    db.commit()

    client.get("/guest/session", headers=_auth(token))
    db.refresh(session)
    first = session.last_active_at
    assert first == now  # the database's clock, not the app's

    client.get("/guest/session", headers=_auth(token))
    db.refresh(session)
    assert session.last_active_at == first  # within 60 s: no second write


# --- deletion (SCRUM-541 calls this) -----


def test_delete_guest_session_data_removes_chats_and_mappings(client, db) -> None:
    token, other = _start(client), _start(client)
    for t in (token, other):
        _accept(client, t)
    conversation_id = uuid.UUID(_ask(client, token).json()["conversation_id"])
    other_conversation = uuid.UUID(_ask(client, other).json()["conversation_id"])
    session, other_session = _session(db, token), _session(db, other)
    for scope_id in (conversation_id, other_conversation):
        db.add(
            RedactionPlaceholder(
                scope_type="conversation",
                scope_id=scope_id,
                entity_type="person",
                placeholder="[شخص_1]",
                original_value="sealed",
                lookup_key="k" * 64,
            )
        )
    usage = LlmUsage(
        guest_session_id=str(session.id),
        provider="mock",
        model="m",
        purpose="chat",
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        cost_usd_micros=3,
    )
    db.add(usage)
    db.commit()
    account_id = db.scalar(
        select(CreditAccount.id).where(
            CreditAccount.guest_session_id == str(session.id)
        )
    )

    counts = delete_guest_session_data(session.id, db)
    db.commit()

    assert counts["guest_sessions"] == 1
    assert counts["conversations"] == 1
    assert counts["redaction_placeholders"] == 1
    assert counts["llm_usage_unlinked"] == 1
    assert counts["credit_accounts_unlinked"] == 1
    assert db.get(GuestSession, session.id) is None
    assert db.get(Conversation, conversation_id) is None
    assert not db.scalars(
        select(Message).where(Message.conversation_id == conversation_id)
    ).all()
    assert not db.scalars(
        select(RedactionPlaceholder).where(
            RedactionPlaceholder.scope_id == conversation_id
        )
    ).all()
    db.refresh(usage)
    assert usage.guest_session_id is None and usage.total_tokens == 15
    # Credits stay for accounting, unlinked from the session (SCRUM-542).
    account = db.get(CreditAccount, account_id)
    assert (account.guest_session_id, account.balance) == (None, 2)
    ledger = select(CreditLedger.id).where(CreditLedger.account_id == account_id)
    assert len(db.scalars(ledger).all()) == 2
    # The other guest is untouched.
    assert db.get(GuestSession, other_session.id) is not None
    assert db.get(Conversation, other_conversation) is not None
    assert db.scalars(
        select(RedactionPlaceholder).where(
            RedactionPlaceholder.scope_id == other_conversation
        )
    ).all()
    _expect_401(client, token)


def test_an_answer_finished_after_the_next_question_stays_after_its_own(db) -> None:
    """Review fix (SCRUM-542): the client stopped the stream after a sentence
    and asked again; the first answer is saved later but reads in order."""
    user = User(
        email=f"u-{uuid.uuid4().hex[:8]}@example.com",
        role="client",
        password_hash=hash_password("Password123!"),
    )
    db.add(user)
    db.flush()
    conversation = Conversation(id=uuid.uuid4(), user_id=user.id, type="qa")
    db.add(conversation)
    db.flush()
    asked_at = db.scalar(select(func.now()))
    first, second = (
        Message(
            id=uuid.uuid4(),
            conversation_id=conversation.id,
            sender="user",
            content=text,
            created_at=asked_at + timedelta(seconds=n),
        )
        for n, text in ((0, "س1"), (1, "س2"))
    )
    db.add_all([first, second])
    db.commit()

    chat_svc._finish(db, conversation.id, second.id, answered())  # A2 first
    chat_svc._finish(db, conversation.id, first.id, answered())

    rows = db.scalars(
        select(Message)
        .where(Message.conversation_id == conversation.id)
        .order_by(Message.created_at)
    ).all()
    assert [(m.sender, m.content) for m in rows] == [
        ("user", "س1"),
        ("assistant", chat_svc.reply_text(answered())),
        ("user", "س2"),
        ("assistant", chat_svc.reply_text(answered())),
    ]
