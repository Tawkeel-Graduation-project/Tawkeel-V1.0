"""Credits against PostgreSQL (SCRUM-542): grants, charging, refunds, replay,
parallel requests, guests, admin grants, the append-only ledger, the API,
deletion and the migration.

Most tests run in a rolled-back transaction. The concurrency tests need real
parallel transactions: they commit guest-only rows and remove them at the end.
"""

import asyncio
import os
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from services.credits.service import (
    STALE_AFTER,
    CreditsExhaustedError,
    Policy,
    Subject,
    balance_of,
    consume_credit,
    grant_credits,
    keep_charge,
    refund_credit,
)
from services.legal.consent import record_consent
from services.legal.registry import ACCOUNT_DOCS, CURRENT
from services.llm.exceptions import BudgetExceededError
from services.rag.presenter import AssistantReply, ReplyKind
from services.security.deletion import delete_user_personal_data
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.db.models import AuditEvent, CreditAccount, CreditLedger, User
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

from test_request_send_integration import _user  # noqa: E402

POLICY = Policy(monthly=30, guest=3)
DEC = datetime(2026, 12, 18, 10, tzinfo=UTC)
JAN = datetime(2027, 1, 2, 10, tzinfo=UTC)
MIGRATION = next(
    (Path(__file__).parents[1] / "alembic" / "versions").glob("c9e4a7b2d615_*.py")
)
OPEN_CHARGES = next(MIGRATION.parent.glob("e5a1c8d4b736_*.py"))


@pytest.fixture(scope="module")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True, pool_size=25)
    if not inspect(engine).has_table("credit_ledger"):
        pytest.fail("credit_ledger missing; run alembic upgrade head", pytrace=False)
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
def api(db):
    acting: dict[str, User] = {}
    app.dependency_overrides[get_current_user] = lambda: acting["user"]

    def session():
        try:
            yield db
        except Exception:
            db.rollback()
            raise

    app.dependency_overrides[get_db] = session

    def act_as(user: User) -> None:
        acting["user"] = user

    with patch("services.credits.service.Policy.from_settings", return_value=POLICY):
        try:
            with TestClient(app, raise_server_exceptions=False) as client:
                yield client, act_as
        finally:
            app.dependency_overrides.clear()


def _client(db: Session, role: str = "client") -> User:
    user = _user(db, role=role)
    for doc in ACCOUNT_DOCS:
        record_consent(db, user.id, doc, CURRENT[doc])
    db.commit()
    return user


def _rows(db: Session, subject_user: User) -> list[CreditLedger]:
    db.expire_all()
    return list(
        db.scalars(
            select(CreditLedger)
            .join(CreditAccount)
            .where(CreditAccount.user_id == subject_user.id)
            .order_by(CreditLedger.created_at)
        )
    )


def _consume(db, subject, key=None, now=DEC, policy=POLICY):
    charge = consume_credit(
        db, subject, key or str(uuid.uuid4()), now=now, policy=policy
    )
    db.commit()
    return charge


def _answered(db, subject, now=DEC):
    """A question that got its answer, so its charge is settled."""
    key = str(uuid.uuid4())
    charge = _consume(db, subject, key=key, now=now)
    keep_charge(db, subject, key, attempt=charge.key, now=now)
    db.commit()
    return charge


def _reply(kind: ReplyKind) -> AssistantReply:
    return AssistantReply(kind=kind)


def _fake_ask(kind: ReplyKind | None = None, raises: BaseException | None = None):
    async def ask(db, **kwargs):
        if raises is not None:
            raise raises
        return uuid.uuid4(), _reply(kind)

    return ask


def _fake_stream(kind: ReplyKind):
    async def ask_stream(db, **kwargs):
        yield {"type": "started", "conversation_id": str(uuid.uuid4())}
        yield {"type": "reply", "reply": _reply(kind).model_dump(mode="json")}

    return ask_stream


def _chat(client, key: str | None = None, path: str = "/client/chat"):
    headers = {"Idempotency-Key": key} if key else {}
    return client.post(path, json={"question": "ما حقوقي؟"}, headers=headers)


# --- the monthly grant ---------------------------------------------------------------


def test_the_first_question_of_a_month_tops_up_to_the_allowance(db) -> None:
    user = _client(db)
    subject = Subject.user(user.id)
    assert _answered(db, subject).balance == 29
    assert _answered(db, subject).balance == 28  # same month: no second grant
    rows = _rows(db, user)
    assert [(r.reason, r.delta, r.balance_after) for r in rows] == [
        ("monthly_grant", 30, 30),
        ("question", -1, 29),
        ("question", -1, 28),
    ]
    assert rows[0].idempotency_key == "monthly:2026-12"

    # A new Cairo month: back up to 30, never more.
    assert _answered(db, subject, now=JAN).balance == 29
    assert [(r.reason, r.delta) for r in _rows(db, user)][-2:] == [
        ("monthly_grant", 2),
        ("question", -1),
    ]


def test_the_month_is_the_cairo_month(db) -> None:
    user = _client(db)
    subject = Subject.user(user.id)
    _consume(db, subject, now=datetime(2026, 12, 31, 22, 30, tzinfo=UTC))
    # 22:30 UTC on Dec 31 is 00:30 on Jan 1 in Cairo (UTC+2 in winter).
    assert _rows(db, user)[0].idempotency_key == "monthly:2027-01"


def test_a_late_request_from_the_old_month_never_moves_the_month_back(db) -> None:
    user = _client(db)
    subject = Subject.user(user.id)
    _answered(db, subject, now=DEC)  # 30 granted, 29 left
    _answered(db, subject, now=JAN)  # topped up by 1, 29 left
    # Read the clock in December, got the lock after January's grant.
    assert _answered(db, subject, now=DEC).balance == 28
    assert _answered(db, subject, now=JAN).balance == 27
    db.expire_all()
    assert (
        db.scalar(select(CreditAccount.period).where(CreditAccount.user_id == user.id))
        == "2027-01"
    )
    grants = [r.idempotency_key for r in _rows(db, user) if r.reason == "monthly_grant"]
    assert grants == ["monthly:2026-12", "monthly:2027-01"]


def test_a_grant_above_the_allowance_is_not_cut(db) -> None:
    user = _client(db)
    grant_credits(db, user.id, 20, idempotency_key="a", now=DEC, policy=POLICY)
    db.commit()
    assert _consume(db, Subject.user(user.id), now=JAN).balance == 49
    assert [r.reason for r in _rows(db, user)] == [
        "monthly_grant",
        "admin_grant",
        "question",  # January: 50 is above 30, so no grant row
    ]
    db.expire_all()
    assert (
        db.scalar(select(CreditAccount.period).where(CreditAccount.user_id == user.id))
        == "2027-01"
    )


# --- running out, refunds and replays ------------------------------------------------


def test_running_out_is_402_with_the_reset_time(api, db) -> None:
    client, act_as = api
    user = _client(db)
    act_as(user)
    with patch("app.client.router.ask", _fake_ask(ReplyKind.ANSWERED)):
        for left in (29, 28):
            assert _chat(client).json()["credits_remaining"] == left
        account = db.scalar(
            select(CreditAccount).where(CreditAccount.user_id == user.id)
        )
        account.balance = 0  # as after 30 questions (tests only: no ledger row)
        db.commit()
        resp = _chat(client)
    assert resp.status_code == 402
    detail = resp.json()["detail"]
    assert detail["code"] == "credits_exhausted"
    assert detail["retryable"] is False and detail["login_required"] is False
    assert detail["resets_at"].endswith("Z") and detail["message_ar"]
    assert datetime.fromisoformat(detail["resets_at"]) > datetime.now(UTC)


@pytest.mark.parametrize(
    ("ask", "refunded"),
    [
        (_fake_ask(ReplyKind.ANSWERED), False),
        (_fake_ask(ReplyKind.NO_SOURCE), False),
        (_fake_ask(ReplyKind.TEMPORARILY_UNAVAILABLE), True),  # provider, timeout
        (_fake_ask(ReplyKind.ANSWER_FAILED), True),
        (_fake_ask(ReplyKind.CLARIFICATION), True),
        (
            _fake_ask(raises=BudgetExceededError(BudgetExceededError.BUDGET_EXCEEDED)),
            True,
        ),
        (_fake_ask(raises=RuntimeError("boom")), True),
    ],
)
def test_a_question_without_an_answer_is_given_back(api, db, ask, refunded) -> None:
    client, act_as = api
    user = _client(db)
    act_as(user)
    with patch("app.client.router.ask", ask):
        resp = _chat(client, key=str(uuid.uuid4()))
    reasons = [r.reason for r in _rows(db, user)]
    if refunded:
        assert reasons == ["monthly_grant", "question", "refund"]
        assert _rows(db, user)[-1].balance_after == 30
        if resp.status_code == 200:
            assert resp.json()["credits_remaining"] == 30
    else:
        assert reasons == ["monthly_grant", "question"]
        assert resp.json()["credits_remaining"] == 29


def test_the_budget_check_refuses_before_any_charge(api, db) -> None:
    client, act_as = api
    user = _client(db)
    act_as(user)
    exc = BudgetExceededError(BudgetExceededError.BUDGET_EXCEEDED)
    with patch("app.client.router.check_budget", side_effect=exc):
        assert _chat(client).status_code == 503
    assert _rows(db, user) == []


def test_a_replayed_key_is_charged_once(api, db) -> None:
    client, act_as = api
    user = _client(db)
    act_as(user)
    key = str(uuid.uuid4())
    with patch("app.client.router.ask", _fake_ask(ReplyKind.ANSWERED)) as _:
        assert _chat(client, key).status_code == 200
        again = _chat(client, key)
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "duplicate_request"
    assert [r.reason for r in _rows(db, user)] == ["monthly_grant", "question"]
    # The service returns the original charge.
    replay = consume_credit(db, Subject.user(user.id), key, now=DEC, policy=POLICY)
    assert (replay.balance, replay.replayed) == (29, True)
    assert _chat(client, "not-a-uuid").status_code == 422


def test_refunds_are_idempotent(db) -> None:
    user = _client(db)
    subject = Subject.user(user.id)
    _consume(db, subject, key="k1")
    assert refund_credit(db, subject, "k1") == 30
    assert refund_credit(db, subject, "k1") is None
    assert refund_credit(db, subject, "never-charged") is None
    db.commit()
    assert [r.reason for r in _rows(db, user)] == [
        "monthly_grant",
        "question",
        "refund",
    ]


def _open(db, user) -> dict:
    db.expire_all()
    return db.scalar(
        select(CreditAccount.open_charges).where(CreditAccount.user_id == user.id)
    )


def test_a_charge_nobody_settled_is_given_back_later(db) -> None:
    """Noura's review of #557: the server stopped in the middle of the answer."""
    user = _client(db)
    subject = Subject.user(user.id)
    assert _consume(db, subject, key="k").balance == 29
    assert list(_open(db, user)) == ["question:k"]

    soon = DEC + STALE_AFTER - timedelta(seconds=1)  # maybe still being answered
    assert _consume(db, subject, key="k", now=soon).replayed
    assert balance_of(db, subject, now=soon, policy=POLICY) == 29

    late = DEC + STALE_AFTER
    assert balance_of(db, subject, now=late, policy=POLICY) == 30
    again = _consume(db, subject, key="k", now=late)
    assert (again.balance, again.replayed) == (29, False)
    assert [r.idempotency_key for r in _rows(db, user)[1:]] == [
        "question:k",
        "refund:k",
        "question:k#2",
    ]
    # Settled now: never given back.
    assert keep_charge(db, subject, "k", attempt=again.key) is None
    db.commit()
    assert _open(db, user) == {}
    assert balance_of(db, subject, now=late + STALE_AFTER, policy=POLICY) == 29


def test_the_last_credit_comes_back_and_a_new_month_adds_nothing_on_top(db) -> None:
    user = _client(db)
    subject, one = Subject.user(user.id), Policy(monthly=1, guest=1)
    _consume(db, subject, key="lost", policy=one)
    assert not _consume(db, subject, now=DEC + STALE_AFTER, policy=one).replayed
    # Still open when January starts: the allowance, not one more.
    assert _consume(db, subject, now=JAN, policy=one).balance == 0


def test_a_slow_answer_is_never_free_and_never_charged_twice(db) -> None:
    """It outlives STALE_AFTER: its credit comes back while it is written."""
    user = _client(db)
    subject = Subject.user(user.id)
    slow = _consume(db, subject, key="slow")
    late = DEC + STALE_AFTER
    assert _consume(db, subject, key="other", now=late).balance == 29
    # The answer arrives after all: charged again, once.
    assert keep_charge(db, subject, "slow", attempt=slow.key, now=late) == 28
    assert keep_charge(db, subject, "slow", attempt=slow.key, now=late) is None
    db.commit()
    assert balance_of(db, subject, now=late, policy=POLICY) == 28
    assert _rows(db, user)[-1].idempotency_key == "question:slow#2"


@pytest.mark.parametrize("answered", [True, False])
def test_a_slow_question_never_settles_its_resend(db, answered) -> None:
    user = _client(db)
    subject = Subject.user(user.id)
    slow = _consume(db, subject, key="k")
    late = DEC + STALE_AFTER
    resent = _consume(db, subject, key="k", now=late)  # given back, charged again
    assert (resent.balance, resent.key) == (29, "question:k#2")
    if answered:
        assert keep_charge(db, subject, "k", attempt=slow.key, now=late) is None
    else:
        assert refund_credit(db, subject, "k", attempt=slow.key, now=late) is None
    db.commit()
    assert list(_open(db, user)) == ["question:k#2"]
    # The resend settles itself: here it failed too, and is given back once.
    assert refund_credit(db, subject, "k", attempt=resent.key, now=late) == 30
    assert refund_credit(db, subject, "k", attempt=resent.key, now=late) is None
    db.commit()
    assert _open(db, user) == {}


def test_the_routes_settle_every_charge(api, db) -> None:
    client, act_as = api
    user = _client(db)
    act_as(user)
    for kind in (ReplyKind.ANSWERED, ReplyKind.ANSWER_FAILED):
        with patch("app.client.router.ask", _fake_ask(kind)):
            assert _chat(client).status_code == 200
        assert _open(db, user) == {}


def test_a_refund_that_failed_is_given_back_later(api, db) -> None:
    client, act_as = api
    user = _client(db)
    act_as(user)
    with (
        patch("app.client.router.ask", _fake_ask(ReplyKind.ANSWER_FAILED)),
        patch("app.credits.charging.refund_credit", side_effect=RuntimeError),
    ):
        assert _chat(client).json()["credits_remaining"] == 29
    assert len(_open(db, user)) == 1
    later = datetime.now(UTC) + STALE_AFTER
    left = balance_of(db, Subject.user(user.id), now=later, policy=POLICY)
    assert left == 30


def test_a_retry_after_a_refund_is_charged_again(api, db) -> None:
    """SCRUM-542 review: a failed question is given back; retrying it with the
    same Idempotency-Key is a new attempt, not a 409."""
    client, act_as = api
    user = _client(db)
    act_as(user)
    key = str(uuid.uuid4())
    with patch("app.client.router.ask", _fake_ask(ReplyKind.ANSWER_FAILED)):
        assert _chat(client, key).json()["credits_remaining"] == 30
    with patch("app.client.router.ask", _fake_ask(ReplyKind.ANSWERED)):
        retry = _chat(client, key)
        assert retry.status_code == 200
        assert retry.json()["credits_remaining"] == 29
        assert _chat(client, key).status_code == 409  # answered: now a replay
    rows = _rows(db, user)
    assert [(r.reason, r.idempotency_key) for r in rows[1:]] == [
        ("question", f"question:{key}"),
        ("refund", f"refund:{key}"),
        ("question", f"question:{key}#2"),
    ]
    # The refund of a later attempt uses its own key, once.
    subject = Subject.user(user.id)
    assert refund_credit(db, subject, key) == 30
    assert refund_credit(db, subject, key) is None
    db.commit()
    assert _rows(db, user)[-1].idempotency_key == f"refund:{key}#2"


# --- the stream ----------------------------------------------------------------------


def test_the_stream_refuses_before_streaming(api, db) -> None:
    client, act_as = api
    user = _client(db)
    act_as(user)
    db.add(
        CreditAccount(user_id=user.id, balance=0, period=f"{datetime.now(UTC):%Y-%m}")
    )
    db.commit()
    with patch("app.client.router.ask_stream", _fake_stream(ReplyKind.ANSWERED)):
        resp = _chat(client, path="/client/chat/stream")
    assert resp.status_code == 402
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.json()["detail"]["code"] == "credits_exhausted"


@pytest.mark.parametrize(("kind", "left"), [("answered", 29), ("answer_failed", 30)])
def test_stream_events_carry_the_remaining_credits(api, db, kind, left) -> None:
    client, act_as = api
    user = _client(db)
    act_as(user)
    with patch("app.client.router.ask_stream", _fake_stream(ReplyKind(kind))):
        resp = _chat(client, path="/client/chat/stream")
    import json

    started, reply = [json.loads(line) for line in resp.text.splitlines()]
    assert started["credits_remaining"] == 29  # charged before streaming
    assert reply["credits_remaining"] == left


async def _open_stream(db, user, key, events):
    """The stream route called directly (no HTTP), to drive the response by
    hand: which events reach the client, and when it leaves."""
    from app.client.router import ask_legal_assistant_stream
    from app.client.schemas import ChatRequest
    from app.core.config import get_settings
    from app.credits.charging import QuestionCharge

    async def ask_stream(db, **kwargs):
        for event in events:
            yield event

    charge = QuestionCharge(db, Subject.user(user.id), key)
    with (
        patch("services.credits.service.Policy.from_settings", return_value=POLICY),
        patch("app.client.router.ask_stream", ask_stream),
        patch("app.client.router.bind_usage", lambda provider, **_: provider),
    ):
        return await ask_legal_assistant_stream(
            ChatRequest(question="ما حقوقي؟"),
            db=db,
            current_user=user,
            settings=get_settings(),
            provider=None,
            embedder=None,
            cache=None,
            credit=charge,
        )


STARTED = {"type": "started", "conversation_id": str(uuid.uuid4())}
CLAIM = {"type": "claim", "claim": {"text": "..."}}


@pytest.mark.parametrize(
    ("sent", "refunded"),
    [(1, True), (2, False)],  # left after "started" / after the first claim
    ids=["before_any_claim", "after_a_claim"],
)
def test_a_disconnect_after_a_claim_keeps_the_credit(db, sent, refunded) -> None:
    """SCRUM-542 review: reading the claims then leaving before ``reply`` must
    not give the credit back; leaving before any claim does."""
    user = _client(db)

    async def read_then_leave():
        events = [STARTED, CLAIM, CLAIM]
        resp = await _open_stream(db, user, str(uuid.uuid4()), events)
        body = resp.body_iterator
        for _ in range(sent):
            await body.__anext__()
        await body.aclose()  # the client went away

    with patch("services.credits.service.Policy.from_settings", return_value=POLICY):
        asyncio.run(read_then_leave())
    reasons = [r.reason for r in _rows(db, user)]
    assert reasons == ["monthly_grant", "question"] + (["refund"] if refunded else [])


def test_a_client_gone_before_the_body_starts_gets_the_credit_back(db) -> None:
    """SCRUM-542 review: the charge is taken before the response; if sending
    fails at once, ``lines()`` never runs and the response gives it back."""
    user = _client(db)

    async def open_then_fail():
        resp = await _open_stream(db, user, str(uuid.uuid4()), [STARTED, CLAIM])
        await resp(scope, receive, send)

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        raise OSError("client gone")

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    with patch("services.credits.service.Policy.from_settings", return_value=POLICY):
        with pytest.raises(Exception):  # noqa: B017 - ClientDisconnect or OSError
            asyncio.run(open_then_fail())
    assert [r.reason for r in _rows(db, user)] == [
        "monthly_grant",
        "question",
        "refund",
    ]


# --- races (real parallel transactions) ----------------------------------------------


def _parallel(test_engine, subject, keys, policy):
    barrier = threading.Barrier(len(keys))
    results: list = []

    def worker(key):
        with Session(test_engine) as session:
            barrier.wait()
            try:
                results.append(consume_credit(session, subject, key, policy=policy))
                session.commit()
            except CreditsExhaustedError:
                session.commit()
                results.append("exhausted")

    threads = [threading.Thread(target=worker, args=(k,)) for k in keys]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def _cleanup(test_engine, guest_ids) -> None:
    with test_engine.begin() as conn:
        conn.execute(
            text("ALTER TABLE credit_ledger DISABLE TRIGGER credit_ledger_no_change")
        )
        ids = select(CreditAccount.id).where(
            CreditAccount.guest_session_id.in_(guest_ids)
        )
        conn.execute(
            CreditLedger.__table__.delete().where(CreditLedger.account_id.in_(ids))
        )
        conn.execute(
            CreditAccount.__table__.delete().where(
                CreditAccount.guest_session_id.in_(guest_ids)
            )
        )
        conn.execute(
            text("ALTER TABLE credit_ledger ENABLE TRIGGER credit_ledger_no_change")
        )


def test_twenty_parallel_questions_with_five_credits(test_engine) -> None:
    guest = f"guest:{uuid.uuid4()}"
    try:
        # A new subject: the account is created by the race itself.
        results = _parallel(
            test_engine,
            Subject.guest(guest),
            [str(uuid.uuid4()) for _ in range(20)],
            Policy(monthly=30, guest=5),
        )
        charged = [r for r in results if r != "exhausted"]
        assert len(charged) == 5 and results.count("exhausted") == 15
        assert sorted(c.balance for c in charged) == [0, 1, 2, 3, 4]
        with Session(test_engine) as s:
            account = s.scalar(
                select(CreditAccount).where(CreditAccount.guest_session_id == guest)
            )
            rows = list(
                s.scalars(
                    select(CreditLedger).where(CreditLedger.account_id == account.id)
                )
            )
        assert account.balance == 0
        assert sorted(r.reason for r in rows) == ["guest_grant"] + ["question"] * 5
        assert min(r.balance_after for r in rows) == 0
    finally:
        _cleanup(test_engine, [guest])


def test_the_same_key_in_parallel_is_charged_once(test_engine) -> None:
    guest = f"guest:{uuid.uuid4()}"
    try:
        results = _parallel(test_engine, Subject.guest(guest), ["same"] * 10, POLICY)
        assert sum(not r.replayed for r in results) == 1
        assert {r.balance for r in results} == {2}
    finally:
        _cleanup(test_engine, [guest])


# --- guests, unlimited roles, admin grants -------------------------------------------


def test_a_guest_gets_three_once_then_must_log_in(db) -> None:
    subject = Subject.guest(f"guest:{uuid.uuid4()}")
    assert [_consume(db, subject).balance for _ in range(3)] == [2, 1, 0]
    with pytest.raises(CreditsExhaustedError) as caught:
        consume_credit(db, subject, "4th", now=DEC, policy=POLICY)
    assert caught.value.login_required is True and caught.value.resets_at is None
    db.commit()
    reasons = db.scalars(
        select(CreditLedger.reason)
        .join(CreditAccount)
        .where(CreditAccount.guest_session_id == subject.guest_session_id)
    ).all()
    assert sorted(reasons) == ["guest_grant", "question", "question", "question"]


@pytest.mark.parametrize("role", ["admin", "lawyer"])
def test_admins_and_lawyers_are_unlimited(api, db, role) -> None:
    client, act_as = api
    user = _client(db, role=role)
    act_as(user)
    assert client.get("/credits").json() == {
        "balance": None,
        "monthly_allowance": None,
        "resets_at": None,
        "unlimited": True,
    }
    from app.credits.charging import get_question_charge

    assert get_question_charge(db, user, "k").charge() is None
    assert _rows(db, user) == []


def test_an_admin_grant_is_ledgered_and_audited(api, db) -> None:
    client, act_as = api
    admin, target = _client(db, role="admin"), _client(db)
    act_as(admin)
    key = str(uuid.uuid4())
    body = {"user_id": str(target.id), "amount": 5, "note": "تعويض عن عطل"}
    resp = client.post(
        "/admin/credits/grant", json=body, headers={"Idempotency-Key": key}
    )
    assert resp.status_code == 200
    assert resp.json() == {"user_id": str(target.id), "granted": 5, "balance": 35}
    again = client.post(
        "/admin/credits/grant", json=body, headers={"Idempotency-Key": key}
    )
    assert again.json()["balance"] == 35  # the same grant, not a second one

    rows = _rows(db, target)
    assert [(r.reason, r.delta, r.note) for r in rows] == [
        ("monthly_grant", 30, None),
        ("admin_grant", 5, "تعويض عن عطل"),
    ]
    [event] = db.scalars(
        select(AuditEvent).where(
            AuditEvent.action == "credits.granted",
            AuditEvent.created_at >= func.now(),  # this test's transaction only
        )
    ).all()
    assert event.actor_id == admin.id
    assert event.after == {"user_id": str(target.id), "amount": 5}

    lawyer = _client(db, role="lawyer")
    for user_id, status in ((lawyer.id, 409), (uuid.uuid4(), 404)):
        resp = client.post(
            "/admin/credits/grant", json={**body, "user_id": str(user_id)}
        )
        assert resp.status_code == status
    assert (
        client.post("/admin/credits/grant", json={**body, "amount": 1001}).status_code
        == 422
    )
    act_as(target)
    assert client.post("/admin/credits/grant", json=body).status_code == 403


# --- the ledger: append-only, own rows only ------------------------------------------


def test_the_ledger_is_append_only(db) -> None:
    user = _client(db)
    grant_credits(db, user.id, 2, idempotency_key="a", note="x", now=DEC, policy=POLICY)
    db.commit()
    row = _rows(db, user)[-1]
    for sql in (
        "UPDATE credit_ledger SET delta = 99 WHERE id = :id",
        "UPDATE credit_ledger SET note = NULL, delta = 99 WHERE id = :id",
        "DELETE FROM credit_ledger WHERE id = :id",
    ):
        with pytest.raises(DBAPIError, match="append-only"), db.begin_nested():
            db.execute(text(sql), {"id": row.id})
    # The one change allowed: clearing a note (delete-my-data).
    db.execute(
        text("UPDATE credit_ledger SET note = NULL WHERE id = :id"), {"id": row.id}
    )
    with pytest.raises(DBAPIError), db.begin_nested():
        db.execute(
            text("UPDATE credit_accounts SET balance = -1 WHERE user_id = :u"),
            {"u": user.id},
        )


def test_credits_and_ledger_show_only_your_own(api, db) -> None:
    client, act_as = api
    me, other = _client(db), _client(db)
    for user in (me, other):
        _consume(db, Subject.user(user.id), now=datetime.now(UTC))
    act_as(me)
    state = client.get("/credits").json()
    assert (state["balance"], state["monthly_allowance"], state["unlimited"]) == (
        29,
        30,
        False,
    )
    assert state["resets_at"].endswith("Z")

    page = client.get("/credits/ledger?limit=1").json()
    assert [i["reason"] for i in page["items"]] == ["question"]
    assert page["items"][0]["balance_after"] == 29 and page["next_before"]
    rest = client.get(f"/credits/ledger?before={page['next_before']}").json()
    assert [i["reason"] for i in rest["items"]] == ["monthly_grant"]
    assert rest["next_before"] is None

    others_row = _rows(db, other)[0].id
    assert client.get(f"/credits/ledger?before={others_row}").status_code == 422
    # A new account sees the allowance before its first question.
    act_as(_client(db))
    assert client.get("/credits").json()["balance"] == 30


# --- deletion and the migration ------------------------------------------------------


def test_delete_my_data_anonymizes_and_keeps_the_rows(db) -> None:
    user = _client(db)
    grant_credits(
        db, user.id, 3, idempotency_key="a", note="ملاحظة", now=DEC, policy=POLICY
    )
    _consume(db, Subject.user(user.id))
    account_id = db.scalar(
        select(CreditAccount.id).where(CreditAccount.user_id == user.id)
    )

    result = delete_user_personal_data(db, user_id=user.id)
    db.commit()

    db.expire_all()
    account = db.get(CreditAccount, account_id)
    assert account.user_id is None and account.balance == 32
    rows = list(
        db.scalars(select(CreditLedger).where(CreditLedger.account_id == account_id))
    )
    assert len(rows) == 3 and all(r.note is None for r in rows)
    assert result.counts["credit_accounts_anonymized"] == 1
    assert result.counts["credit_notes_cleared"] == 1


def _run(db: Session, step: str, migration: Path = MIGRATION) -> None:
    db.flush()
    namespace: dict = {}
    exec(compile(migration.read_text(), str(migration), "exec"), namespace)
    with Operations.context(MigrationContext.configure(db.connection())):
        namespace[step]()


def test_migration_down_and_up(db) -> None:
    _run(db, "downgrade")
    assert not inspect(db.connection()).has_table("credit_ledger")
    assert not inspect(db.connection()).has_table("credit_accounts")
    _run(db, "upgrade")
    assert inspect(db.connection()).has_table("credit_ledger")
    _run(db, "upgrade", OPEN_CHARGES)
    _run(db, "downgrade", OPEN_CHARGES)
    _run(db, "upgrade", OPEN_CHARGES)
    user = _client(db)
    assert _consume(db, Subject.user(user.id)).balance == 29
