"""The analytics queries (SCRUM-603): scripts/analytics.sql, run as it is, after
real requests to the API. Every test gets its own database, so the counts are
exact, and requests really commit."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.testclient import TestClient
from services.audit.actions import AuditAction
from services.credits.types import CreditReason
from services.guest.deletion import delete_guest_session_data
from services.guest.sessions import hash_value
from services.lawyers.verification_states import VerificationStatus
from services.legal.registry import CURRENT, GUEST_NOTICE, PRIVACY, TERMS
from services.rag import chat as chat_svc
from services.rag.presenter import AssistantReply, ReplyKind
from services.security.verification_storage import EncryptedVerificationStore
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.account.router import get_verification_store
from app.auth.guest_abuse import GuestAbuseLimiter, get_guest_abuse_limiter
from app.auth.rate_limit import InMemoryRateLimiter, get_login_rate_limiter
from app.client.router import get_answer_cache, get_chat_embedder, get_chat_provider
from app.db.models import GuestSession, LawyerProfile, User
from app.db.session import create_app_engine, get_db
from app.guest.router import get_captcha_verifier
from app.main import app
from app.meetings.router import meeting_clock
from scripts.seed import DEMO_PASSWORD, seed

test_db_url = os.environ.get("TEST_DATABASE_URL")
if not test_db_url:
    if os.environ.get("CI"):
        pytest.fail("TEST_DATABASE_URL is required in CI but was not set.")
    pytest.skip("TEST_DATABASE_URL is not set", allow_module_level=True)

from test_request_send_integration import _intake  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]
SQL_FILE = BACKEND / "scripts" / "analytics.sql"
DOCS = BACKEND.parent / "docs" / "analytics.md"
PASSWORD = "CorrectPassword123!"
NAME, PHONE, NATIONAL_ID = "منى السيد", "01012345678", "29001011234567"
CASE_TEXT = f"اسمي {NAME} ورقمي {PHONE} وبطاقتي {NATIONAL_ID} وفصلني صاحب العمل"
EVER = (date(2000, 1, 1), date(2100, 1, 1))

GUEST_QUESTION = ("question_answered", "guest")
QUESTION = ("question_answered", "account")
GUEST_CREDITS = ("credits_used", "guest")
CREDITS = ("credits_used", "account")
CLIENT, LAWYER = ("sign_up", "client"), ("sign_up", "lawyer")
SENT, ACCEPTED = ("lawyer_request", "client"), ("acceptance", "lawyer")
BOOKED = ("booking", "client")
FUNNEL = [GUEST_QUESTION, CLIENT, QUESTION, SENT, ACCEPTED, BOOKED]
# What ``journey`` below does.
JOURNEY = {
    GUEST_QUESTION: 1,
    GUEST_CREDITS: 1,
    CLIENT: 1,
    LAWYER: 1,
    QUESTION: 1,
    CREDITS: 1,
    SENT: 1,
    ACCEPTED: 1,
    BOOKED: 1,
}


def _url(name: str) -> str:
    return test_db_url.rsplit("/", 1)[0] + "/" + name


def _admin(sql: str) -> None:
    engine = create_app_engine(
        test_db_url.replace("postgresql:", "postgresql+psycopg:")
    )
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text(sql))
    engine.dispose()


def statements() -> list[str]:
    """The two queries of the file, with its psql variables as bind parameters."""
    source = re.sub(r":'(\w+)'", r":\1", SQL_FILE.read_text())
    return [part for part in source.split(";") if part.strip()]


def run_queries(engine, start: date = EVER[0], end: date = EVER[1]):
    """Both results, in a read-only transaction and another session time zone."""
    with engine.connect() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text("SET LOCAL timezone = 'America/New_York'"))
        return [
            conn.execute(text(sql), {"from_date": start, "to_date": end}).all()
            for sql in statements()
        ]


def counts(engine, start: date = EVER[0], end: date = EVER[1]) -> dict:
    """The per-day result summed over the period. The funnel must agree."""
    per_day, funnel = run_queries(engine, start, end)
    total = Counter()
    for row in per_day:
        total[row.event, row.who] += row.count
    assert [(r.event, r.who) for r in funnel] == FUNNEL
    assert [r.count for r in funnel] == [total[step] for step in FUNNEL]
    return dict(total)


class Api:
    """The real app over HTTP. Only the model and the CAPTCHA are fakes."""

    def __init__(self, engine, http: TestClient) -> None:
        self.engine, self.http = engine, http

    def guest(self) -> dict[str, str]:
        started = self.http.post(
            "/guest/session", json={"device_id": f"device-{uuid.uuid4().hex}"}
        )
        headers = {"Authorization": f"Bearer {started.json()['guest_token']}"}
        notice = {"version": CURRENT[GUEST_NOTICE]}
        accepted = self.http.post("/guest/notice", json=notice, headers=headers)
        assert accepted.status_code == 200, accepted.text
        return headers

    def register(self, role: str = "client", email: str | None = None, **changes):
        body = {
            "email": email or f"{uuid.uuid4().hex[:10]}@example.com",
            "password": PASSWORD,
            "full_name": NAME,
            "role": role,
            "terms_version": CURRENT[TERMS],
            "privacy_version": CURRENT[PRIVACY],
            "accept_terms": True,
            "accept_privacy": True,
            **changes,
        }
        return self.http.post("/auth/register", json=body)

    def login(self, email: str, password: str = PASSWORD) -> dict[str, str]:
        done = self.http.post(
            "/auth/login", json={"email": email, "password": password}
        )
        assert done.status_code == 200, done.text
        return {"Authorization": f"Bearer {done.json()['access_token']}"}

    def account(self, role: str = "client") -> tuple[str, dict[str, str]]:
        """A new account: its email and sign-in headers. A lawyer is verified."""
        done = self.register(role)
        assert done.status_code == 201, done.text
        email = done.json()["email"]
        if role == "lawyer":
            with Session(self.engine) as db:
                profile = self._profile(db, email)
                profile.verified = True
                profile.verification_status = VerificationStatus.APPROVED.value
                db.commit()
        return email, self.login(email)

    @staticmethod
    def _profile(db: Session, email: str) -> LawyerProfile:
        return db.scalar(
            select(LawyerProfile)
            .join(User, LawyerProfile.user_id == User.id)
            .where(User.email == email)
        )

    def ask(self, headers, path, key=None, kind=ReplyKind.ANSWERED):
        with (
            patch.object(chat_svc, "answer_question", AsyncMock()),
            patch.object(
                chat_svc, "present_outcome", return_value=AssistantReply(kind=kind)
            ),
        ):
            return self.http.post(
                path,
                json={"question": CASE_TEXT},
                headers={**headers, "Idempotency-Key": key or str(uuid.uuid4())},
            )

    def cut_stream(self, headers, path, received: int) -> list[str]:
        """Ask, and leave after ``received`` events. TestClient reads a stream
        to its end, so this drives the app itself, as a server would."""

        async def ask_stream(*_args, **_kwargs):
            yield {"type": "started", "conversation_id": str(uuid.uuid4())}
            for _ in range(3):
                # The app works one event ahead of what it has sent, and a
                # model needs a moment for each claim.
                await asyncio.sleep(0.05)
                yield {"type": "claim", "claim": {"text": "..."}}

        got: list[str] = []
        incoming = [
            {
                "type": "http.request",
                "body": json.dumps({"question": CASE_TEXT}).encode(),
                "more_body": False,
            }
        ]

        async def receive():
            return incoming.pop() if incoming else {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                assert message["status"] == 200
            elif message.get("body"):
                if len(got) == received:
                    raise OSError("the client went away")
                got.append(json.loads(message["body"])["type"])

        all_headers = {**headers, "Content-Type": "application/json"}
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [
                (k.lower().encode(), v.encode()) for k, v in all_headers.items()
            ],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
        }
        router = path.split("/")[1]
        with patch(f"app.{router}.router.ask_stream", ask_stream):
            with pytest.raises(Exception):  # noqa: B017 - ClientDisconnect or OSError
                asyncio.run(app(scope, receive, send))
        return got

    def intake(self, email: str) -> uuid.UUID:
        with Session(self.engine, expire_on_commit=False) as db:
            return _intake(db, db.scalar(select(User).where(User.email == email))).id

    def send(self, headers, intake_id, lawyer_email: str):
        with Session(self.engine) as db:
            lawyer_id = str(self._profile(db, lawyer_email).id)
        return self.http.post(
            f"/client/intakes/{intake_id}/send",
            json={"lawyer_id": lawyer_id},
            headers=headers,
        )

    def accept(self, headers, request_id: str):
        return self.http.post(f"/lawyer/requests/{request_id}/accept", headers=headers)

    def open_mondays(self, headers) -> None:
        week = {"slots": [{"weekday": 0, "start": "10:00", "end": "12:00"}]}
        done = self.http.put("/lawyer/availability/slots", json=week, headers=headers)
        assert done.status_code == 200, done.text

    def book(self, headers, request_id: str, start: str = "2027-01-11T08:00:00Z"):
        """``serve`` fixes the clock to the day before."""
        return self.http.post(
            f"/client/requests/{request_id}/meeting",
            json={"starts_at": start},
            headers=headers,
        )

    def delete_my_data(self, headers) -> None:
        done = self.http.post(
            "/me/delete-data",
            json={"password": PASSWORD, "confirm": "DELETE"},
            headers=headers,
        )
        assert done.status_code == 200, done.text


@contextmanager
def serve(engine, images: Path):
    """The app on ``engine``: one real session per request, as in production."""

    def session():
        with Session(engine, autoflush=False, expire_on_commit=False) as db:
            yield db

    login_limiter = InMemoryRateLimiter(max_failures_per_ip=1000)
    guest_limiter = GuestAbuseLimiter()
    overrides = {
        get_db: session,
        meeting_clock: lambda: datetime(2027, 1, 10, 10, tzinfo=UTC),
        get_login_rate_limiter: lambda: login_limiter,
        get_guest_abuse_limiter: lambda: guest_limiter,
        get_captcha_verifier: lambda: None,
        get_chat_provider: lambda: Mock(),
        get_chat_embedder: lambda: Mock(),
        get_answer_cache: lambda: None,
        get_verification_store: lambda: EncryptedVerificationStore(images),
    }
    app.dependency_overrides.update(overrides)
    try:
        with TestClient(app, raise_server_exceptions=False) as http:
            yield Api(engine, http)
    finally:
        for dependency in overrides:
            app.dependency_overrides.pop(dependency, None)


def journey(api: Api) -> tuple[dict, dict, dict]:
    """One of everything, from a guest's question to a booked meeting."""
    guest = api.guest()
    assert api.ask(guest, "/guest/chat").status_code == 200
    email, client = api.account()
    assert api.ask(client, "/client/chat").status_code == 200
    lawyer_email, lawyer = api.account("lawyer")
    sent = api.send(client, api.intake(email), lawyer_email)
    assert sent.status_code == 201, sent.text
    accepted = api.accept(lawyer, sent.json()["id"])
    assert accepted.status_code == 200, accepted.text
    api.open_mondays(lawyer)
    booked = api.book(client, sent.json()["id"])
    assert booked.status_code == 201, booked.text
    return guest, client, lawyer


def delete_guest(engine, headers) -> None:
    """What the guest cleanup (SCRUM-541) does to a session."""
    token = headers["Authorization"].removeprefix("Bearer ")
    with Session(engine) as db:
        session_id = db.scalar(
            select(GuestSession.id).where(GuestSession.token_hash == hash_value(token))
        )
        delete_guest_session_data(session_id, db)
        db.commit()


@pytest.fixture(scope="module")
def template():
    name = f"tawkeel_analytics_{uuid.uuid4().hex[:12]}"
    _admin(f'CREATE DATABASE "{name}" TEMPLATE template0')
    try:
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND,
            env={**os.environ, "DATABASE_URL": _url(name)},
            check=True,
            capture_output=True,
        )
        yield name
    finally:
        _admin(f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture
def engine(template):
    name = f"tawkeel_analytics_{uuid.uuid4().hex[:12]}"
    _admin(f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
    engine = create_app_engine(
        _url(name).replace("postgresql:", "postgresql+psycopg:", 1)
    )
    yield engine
    engine.dispose()
    _admin(f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture
def api(engine, tmp_path):
    with serve(engine, tmp_path) as running:
        yield running


def _both(*calls) -> list[int]:
    """Run the calls at the same time; their status codes, sorted."""
    start = threading.Barrier(len(calls))
    codes: list[int] = []

    def run(call) -> None:
        start.wait()
        codes.append(call().status_code)

    threads = [threading.Thread(target=run, args=(call,)) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return sorted(codes)


# --- each event, once -----


def test_a_whole_journey_counts_each_event_once(api, engine) -> None:
    assert counts(engine) == {}
    journey(api)
    assert counts(engine) == JOURNEY


@pytest.mark.parametrize("path", ["/guest/chat", "/client/chat"])
def test_only_an_answered_question_counts_and_only_once(api, engine, path) -> None:
    guest = path.startswith("/guest")
    headers = api.guest() if guest else api.account()[1]
    question, credit = (GUEST_QUESTION, GUEST_CREDITS) if guest else (QUESTION, CREDITS)
    before = counts(engine)
    for kind in (ReplyKind.ANSWER_FAILED, ReplyKind.CLARIFICATION):
        assert api.ask(headers, path, kind=kind).status_code == 200
    with patch.object(chat_svc, "answer_question", side_effect=RuntimeError):
        crashed = api.http.post(path, json={"question": CASE_TEXT}, headers=headers)
        assert crashed.status_code == 500
    assert counts(engine) == before

    # Failed, tried again with the same key, answered, then sent once more.
    key = str(uuid.uuid4())
    api.ask(headers, path, key, ReplyKind.TEMPORARILY_UNAVAILABLE)
    assert counts(engine) == before
    assert api.ask(headers, path, key).status_code == 200
    assert api.ask(headers, path, key).status_code == 409
    assert api.ask(headers, path + "/stream", key).status_code == 409
    assert counts(engine) == {**before, question: 1, credit: 1}

    # "No reliable source" is an answer: it costs a credit.
    assert api.ask(headers, path, kind=ReplyKind.NO_SOURCE).status_code == 200
    assert counts(engine) == {**before, question: 2, credit: 2}


@pytest.mark.parametrize("path", ["/guest/chat/stream", "/client/chat/stream"])
def test_a_cut_off_stream_counts_only_if_part_of_the_answer_was_sent(
    api, engine, path
) -> None:
    guest = path.startswith("/guest")
    headers = api.guest() if guest else api.account()[1]
    question = GUEST_QUESTION if guest else QUESTION
    assert api.cut_stream(headers, path, received=0) == []
    assert question not in counts(engine)
    assert api.cut_stream(headers, path, received=2) == ["started", "claim"]
    assert counts(engine)[question] == 1
    assert api.ask(headers, path).status_code == 200  # read to its end
    assert counts(engine)[question] == 2


def test_the_same_question_twice_at_once_counts_once(api, engine) -> None:
    headers, key = api.guest(), str(uuid.uuid4())
    # Patched once around both: patching inside two threads would race.
    with (
        patch.object(chat_svc, "answer_question", AsyncMock()),
        patch.object(
            chat_svc,
            "present_outcome",
            return_value=AssistantReply(kind=ReplyKind.ANSWERED),
        ),
    ):

        def ask():
            return api.http.post(
                "/guest/chat",
                json={"question": CASE_TEXT},
                headers={**headers, "Idempotency-Key": key},
            )

        assert _both(ask, ask) == [200, 409]
    assert counts(engine) == {GUEST_QUESTION: 1, GUEST_CREDITS: 1}


def test_only_a_successful_sign_up_counts(api, engine) -> None:
    email = "mona@example.com"
    assert api.register(terms_version="terms-2020-01-v1").status_code == 409
    assert api.register(password="short").status_code == 422
    with patch("app.auth.service.record_consent", side_effect=RuntimeError):
        assert api.register(email=email).status_code == 500
        assert api.register("lawyer").status_code == 500
    assert counts(engine) == {}

    def sign_up():
        return api.register(email=email)

    assert _both(sign_up, sign_up) == [201, 409]
    assert sign_up().status_code == 409
    assert counts(engine) == {CLIENT: 1}
    assert api.register("lawyer").status_code == 201
    assert counts(engine) == {CLIENT: 1, LAWYER: 1}


def test_a_request_and_its_acceptance_count_once(api, engine) -> None:
    email, client = api.account()
    lawyer_email, lawyer = api.account("lawyer")
    intake = api.intake(email)
    accounts = {CLIENT: 1, LAWYER: 1}

    # Refused or failed: an unverified lawyer, then an error before the commit.
    unverified = api.register("lawyer").json()["email"]
    accounts[LAWYER] += 1
    assert api.send(client, intake, unverified).status_code == 404
    with patch("services.requests.send.notify", side_effect=RuntimeError):
        assert api.send(client, intake, lawyer_email).status_code == 500
    assert counts(engine) == accounts

    def send():
        return api.send(client, intake, lawyer_email)

    assert _both(send, send) == [201, 409]
    assert send().status_code == 409
    assert counts(engine) == {**accounts, SENT: 1}

    [request] = api.http.get("/client/requests", headers=client).json()
    # An error after the audit event was added: it is rolled back with the rest.
    with patch("services.requests.service.Case", side_effect=RuntimeError):
        assert api.accept(lawyer, request["id"]).status_code == 500
    assert counts(engine) == {**accounts, SENT: 1}

    def accept():
        return api.accept(lawyer, request["id"])

    assert _both(accept, accept) == [200, 409]
    assert counts(engine) == {**accounts, SENT: 1, ACCEPTED: 1}

    api.open_mondays(lawyer)
    with patch("services.meetings.service.notify", side_effect=RuntimeError):
        assert api.book(client, request["id"]).status_code == 500
    assert api.book(client, request["id"], "2027-01-12T08:00:00Z").status_code == 409
    assert counts(engine) == {**accounts, SENT: 1, ACCEPTED: 1}

    def book():
        return api.book(client, request["id"])

    assert _both(book, book) == [200, 201]
    booked = {**accounts, SENT: 1, ACCEPTED: 1, BOOKED: 1}
    assert counts(engine) == booked
    # A cancelled meeting was booked all the same.
    [shown] = api.http.get("/client/requests", headers=client).json()
    cancel = f"/client/meetings/{shown['meeting']['id']}/cancel"
    assert api.http.post(cancel, headers=client).status_code == 200
    assert counts(engine) == booked


def test_a_declined_or_cancelled_request_is_sent_but_not_accepted(api, engine) -> None:
    email, client = api.account()
    lawyer_email, lawyer = api.account("lawyer")
    first = api.send(client, api.intake(email), lawyer_email).json()["id"]
    second = api.send(client, api.intake(email), lawyer_email).json()["id"]
    declined = api.http.post(f"/lawyer/requests/{first}/decline", headers=lawyer)
    cancelled = api.http.post(f"/client/requests/{second}/cancel", headers=client)
    assert (declined.status_code, cancelled.status_code) == (200, 200)
    assert counts(engine) == {CLIENT: 1, LAWYER: 1, SENT: 2}


def test_credits_stay_right_if_a_question_costs_more_than_one(api, engine) -> None:
    _, headers = api.account()
    api.ask(headers, "/client/chat")
    api.ask(headers, "/client/chat", kind=ReplyKind.ANSWER_FAILED)
    with engine.begin() as conn, _ledger_editable(conn):
        conn.execute(
            text(
                "UPDATE credit_ledger SET delta = delta * 3 "
                "WHERE reason IN ('question', 'refund')"
            )
        )
    assert counts(engine) == {CLIENT: 1, QUESTION: 1, CREDITS: 3}


@contextmanager
def _ledger_editable(conn):
    """The ledger refuses changes; these tests need another day or price."""
    conn.execute(text("ALTER TABLE credit_ledger DISABLE TRIGGER USER"))
    yield
    conn.execute(text("ALTER TABLE credit_ledger ENABLE TRIGGER USER"))


# --- who is left out -----


def test_demo_accounts_are_left_out(api, engine) -> None:
    with Session(engine) as db:
        seed(db)
        # The demo script's accounts use a subdomain (SCRUM-443).
        db.add(
            User(
                email="client@demo.tawkeel.test",
                password_hash="x",
                full_name="Demo",
                role="client",
            )
        )
        db.commit()
    assert counts(engine) == {}
    demo_email = "mariam.client@tawkeel.test"
    demo_lawyer = "manal_anwer.lawyer@tawkeel.test"
    demo = api.login(demo_email, DEMO_PASSWORD)
    assert api.ask(demo, "/client/chat").status_code == 200
    email, client = api.account()
    lawyer_email, lawyer = api.account("lawyer")
    real = {CLIENT: 1, LAWYER: 1}

    # A demo client's request to a demo lawyer: neither step counts.
    sent = api.send(demo, api.intake(demo_email), demo_lawyer).json()["id"]
    accepting = api.login(demo_lawyer, DEMO_PASSWORD)
    assert api.accept(accepting, sent).status_code == 200
    api.open_mondays(accepting)
    assert api.book(demo, sent).status_code == 201
    assert counts(engine) == real

    # Demo and real accounts can't reach each other (SCRUM-443), but older rows
    # may exist: a real client's request to a demo lawyer is no real acceptance.
    sent = api.send(client, api.intake(email), lawyer_email).json()["id"]
    assert api.accept(lawyer, sent).status_code == 200
    assert counts(engine) == {**real, SENT: 1, ACCEPTED: 1}
    with Session(engine) as db:
        user = db.scalar(select(User).where(User.email == lawyer_email))
        user.email = "old.lawyer@tawkeel.test"
        db.commit()
    assert counts(engine) == {CLIENT: 1, SENT: 1}


def test_nobody_can_sign_up_with_a_demo_address(api) -> None:
    assert api.register(email="someone@tawkeel.test").status_code == 422


# --- deletions -----


def test_deletions_change_no_count(api, engine) -> None:
    guest, client, lawyer = journey(api)
    delete_guest(engine, guest)
    assert counts(engine) == JOURNEY
    api.delete_my_data(client)
    api.delete_my_data(lawyer)
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM requests")) == 0
        assert conn.scalar(text("SELECT count(*) FROM guest_sessions")) == 0
    assert counts(engine) == JOURNEY


# --- days -----


@pytest.mark.parametrize(
    ("instant", "day"),
    [
        ("2027-01-14T21:59:59", "2027-01-14"),  # winter: midnight is 22:00 UTC
        ("2027-01-14T22:00:00", "2027-01-15"),
        ("2027-07-14T20:59:59", "2027-07-14"),  # summer: 21:00 UTC
        ("2027-07-14T21:00:00", "2027-07-15"),
        ("2027-04-29T21:59:59", "2027-04-29"),  # clocks go 00:00 -> 01:00
        ("2027-04-29T22:00:00", "2027-04-30"),
        ("2027-04-30T21:00:00", "2027-05-01"),
        ("2027-10-28T21:00:00", "2027-10-28"),  # clocks go 24:00 -> 23:00
        ("2027-10-28T21:59:59", "2027-10-28"),
        ("2027-10-28T22:00:00", "2027-10-29"),
    ],
)
def test_a_day_is_a_day_in_cairo(happened, instant, day) -> None:
    at, day = datetime.fromisoformat(instant), date.fromisoformat(day)
    with happened.begin() as conn, _ledger_editable(conn):
        for table in ("users", "audit_events"):  # naive columns, in UTC
            conn.execute(text(f"UPDATE {table} SET created_at = :at"), {"at": at})
        conn.execute(
            text("UPDATE credit_ledger SET created_at = :at"),
            {"at": at.replace(tzinfo=UTC)},
        )
    per_day, _ = run_queries(happened)
    assert {row.day for row in per_day} == {day}
    # The range includes both of its days.
    one = timedelta(days=1)
    assert counts(happened, day, day) == JOURNEY
    assert counts(happened, day - 3 * one, day - one) == {}
    assert counts(happened, day + one, day + 3 * one) == {}


@pytest.fixture(scope="module")
def happened(template, tmp_path_factory):
    """One journey, shared by the tests that only move it to another day."""
    name = f"tawkeel_analytics_{uuid.uuid4().hex[:12]}"
    _admin(f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
    engine = create_app_engine(
        _url(name).replace("postgresql:", "postgresql+psycopg:", 1)
    )
    with serve(engine, tmp_path_factory.mktemp("images")) as api:
        journey(api)
    yield engine
    engine.dispose()
    _admin(f'DROP DATABASE "{name}" WITH (FORCE)')


def test_a_question_refunded_after_midnight_counts_on_no_day(api, engine) -> None:
    api.ask(api.guest(), "/guest/chat", kind=ReplyKind.ANSWER_FAILED)
    with engine.begin() as conn, _ledger_editable(conn):
        for reason, at in (
            ("question", "2027-01-14T21:59:59Z"),
            ("refund", "2027-01-14T22:00:01Z"),
        ):
            conn.execute(
                text("UPDATE credit_ledger SET created_at = :at WHERE reason = :r"),
                {"at": datetime.fromisoformat(at), "r": reason},
            )
    assert counts(engine) == {}


# --- the output, the file and the read-only user -----


def test_the_output_holds_no_ids_names_or_text(happened) -> None:
    per_day, funnel = run_queries(happened)
    assert per_day[0]._fields == ("day", "event", "who", "count")
    assert funnel[0]._fields == ("step", "event", "who", "count")
    assert {(r.event, r.who) for r in per_day} == set(JOURNEY)
    printed = repr(per_day) + repr(funnel)
    for private in (NAME, PHONE, NATIONAL_ID, "example.com"):
        assert private not in printed
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}", printed)


def test_both_queries_count_the_same_events() -> None:
    """The definitions are written twice, once per query: change both."""
    first, second = (sql[sql.index("WITH demo") :] for sql in statements())
    end = "-- the result"
    assert first.split(end)[0] == second.split(end)[0]


def test_the_queries_use_names_the_app_still_writes() -> None:
    """A renamed action or reason would make its count drop to zero."""
    source = SQL_FILE.read_text()
    for name in (
        AuditAction.REQUEST_CREATED,
        AuditAction.REQUEST_ACCEPTED,
        AuditAction.MEETING_BOOKED,
        CreditReason.QUESTION,
        CreditReason.REFUND,
        CreditReason.GUEST_GRANT,
    ):
        assert source.count(f"'{name.value}'") >= 2, name


def test_the_documented_user_can_run_the_file_and_nothing_else(
    happened, tmp_path
) -> None:
    """docs/analytics.md: its SQL for the user, then the file with psql."""
    if not shutil.which("psql"):
        if os.environ.get("CI"):
            pytest.fail("psql is required in CI", pytrace=False)
        pytest.skip("needs psql")
    setup = re.search(
        r"```sql\n(CREATE ROLE analytics_reader.*?)```", DOCS.read_text(), re.S
    )[1]
    role = f"analytics_test_{uuid.uuid4().hex[:8]}"
    with happened.begin() as conn:
        conn.execute(text(setup.replace("analytics_reader", role)))
        conn.execute(text(f"ALTER ROLE {role} PASSWORD 'reader-test'"))
    url = happened.url.set(
        drivername="postgresql", username=role, password="reader-test"
    )
    reader = create_engine(url.set(drivername="postgresql+psycopg"))
    try:
        done = subprocess.run(
            [
                *("psql", "-X", "--csv", "-v", "ON_ERROR_STOP=1"),
                *("-v", "from_date=2000-01-01", "-v", "to_date=2100-01-01"),
                *("-f", str(SQL_FILE), url.render_as_string(hide_password=False)),
            ],
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr
        lines = done.stdout.splitlines()
        assert "day,event,who,count" in lines and "step,event,who,count" in lines
        assert "1,question_answered,guest,1" in lines
        assert "5,acceptance,lawyer,1" in lines

        for forbidden in (
            "SELECT full_name FROM users",
            "SELECT password_hash FROM users",
            "SELECT content FROM messages",
            "SELECT summary FROM requests",
            "SELECT after FROM audit_events",
            "SELECT note FROM credit_ledger",
        ):
            with reader.connect() as conn, pytest.raises(DBAPIError) as refused:
                conn.execute(text(forbidden))
            assert "permission denied" in str(refused.value)
        with reader.connect() as conn, pytest.raises(DBAPIError) as refused:
            conn.execute(text("CREATE TEMP TABLE x (y int)"))
        assert "read-only" in str(refused.value)
    finally:
        reader.dispose()
        with happened.begin() as conn:
            conn.execute(text(f"DROP OWNED BY {role}"))
            conn.execute(text(f"DROP ROLE {role}"))
