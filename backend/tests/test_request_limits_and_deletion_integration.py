"""Send limits, and requests against a data deletion (SCRUM-575).

Everything here is really committed, each API call on its own connection, as in
production. ``Calls.meet`` stops one call in the middle until another one waits
for its locks, so each race happens every time.
"""

import os
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi import Depends, Header
from fastapi import Request as HttpRequest
from fastapi.testclient import TestClient
from services.credits.service import (
    Subject,
    consume_credit,
    keep_charge,
    refund_credit,
)
from services.rag.chat import _start as start_chat
from services.security.deletion import PROFILE_CLEARED
from services.security.verification_storage import EncryptedVerificationStore
from sqlalchemy import create_engine, delete, event, func, select, text
from sqlalchemy.orm import Session

from app.account.router import get_verification_store
from app.auth.dependencies import get_current_user
from app.auth.security import hash_password
from app.core.config import get_settings
from app.db.models import (
    AvailabilityBlock,
    AvailabilitySlot,
    CreditAccount,
    CreditLedger,
    LawyerProfile,
    Notification,
    Request,
    User,
)
from app.db.session import get_db
from app.main import app

if not os.environ.get("TEST_DATABASE_URL"):
    if os.environ.get("CI"):
        pytest.fail(
            "TEST_DATABASE_URL is required in CI but was not set.", pytrace=False
        )
    pytest.skip(
        "TEST_DATABASE_URL is not set; skipping database integration tests.",
        allow_module_level=True,
    )

from test_request_send_integration import (  # noqa: E402
    _cleanup,
    _intake,
    _lawyer,
    _user,
)

DAY = 24 * 3600
PASSWORD = "correct horse battery"
WAITING = text(
    "SELECT count(*) FROM pg_stat_activity "
    "WHERE datname = current_database() AND wait_event_type = 'Lock'"
)


@pytest.fixture(scope="module")
def engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, connect_args={"options": "-c timezone=UTC"})
    yield engine
    engine.dispose()


@pytest.fixture
def people(engine):
    """make(role) -> user id; make.intake(owner id) -> intake id. All committed,
    and removed afterwards."""
    users, intakes = set(), set()
    password_hash = hash_password(PASSWORD)

    class Make:
        def __call__(self, role: str) -> uuid.UUID:
            with Session(engine) as db:
                user = (
                    db.get(User, _lawyer(db).user_id)
                    if role == "lawyer"
                    else _user(db, role=role)
                )
                user.password_hash = password_hash
                db.commit()
                users.add(user.id)
                return user.id

        def intake(self, owner: uuid.UUID) -> uuid.UUID:
            with Session(engine) as db:
                intakes.add(wf_id := _intake(db, db.get(User, owner)).id)
                return wf_id

    yield Make()
    _cleanup(engine, users, intakes)


class Calls:
    """The real routes, for a client, a lawyer and an admin."""

    def __init__(self, engine, http: TestClient, people) -> None:
        self.engine, self.http, self.people = engine, http, people
        self.pauses: dict[str, tuple[tuple[str, ...], object]] = {}
        self.after_commit: dict[str, object] = {}
        self.blocked = True  # did the second call of ``meet`` really wait?
        self.client, self.admin = people("client"), people("admin")
        self.lawyer, self.profile = self.new_lawyer()
        self.intake = people.intake(self.client)

    def new_lawyer(self) -> tuple[uuid.UUID, uuid.UUID]:
        """(user id, profile id)"""
        user_id = self.people("lawyer")
        with Session(self.engine) as db:
            profile_id = db.scalar(
                select(LawyerProfile.id).where(LawyerProfile.user_id == user_id)
            )
        return user_id, profile_id

    # --- What the app's dependencies are replaced with

    def session(self, request: HttpRequest):
        name = request.url.path.rsplit("/", 1)[1]
        with (
            self.engine.connect() as conn,
            Session(conn, autoflush=False, expire_on_commit=False) as db,
        ):
            conn.info["call"] = name
            event.listen(
                db, "after_commit", lambda _: self.after_commit.pop(name, int)()
            )
            yield db
            conn.info.pop("call", None)

    def on_statement(self, conn, _cursor, statement, *_) -> None:
        call = conn.info.get("call")
        at, then = self.pauses.get(call, ((), None))
        if then and all(part in statement for part in at):
            del self.pauses[call]
            then()

    # --- Calls

    def post(self, who, path: str, body=None):
        return self.http.post(path, json=body, headers={"who": str(who)})

    def delete(self, who):
        return self.post(
            who, "/me/delete-data", {"password": PASSWORD, "confirm": "DELETE"}
        )

    def send(self, intake=None, profile=None):
        return self.post(
            self.client,
            f"/client/intakes/{intake or self.intake}/send",
            {"lawyer_id": str(profile or self.profile)},
        )

    def sent(self, **where) -> uuid.UUID:
        resp = self.send(**where)
        assert resp.status_code == 201, resp.text
        return uuid.UUID(resp.json()["id"])

    def act(self, action: str, request_id: uuid.UUID):
        who, side = (
            (self.client, "client") if action == "cancel" else (self.lawyer, "lawyer")
        )
        return self.post(who, f"/{side}/requests/{request_id}/{action}")

    def unverify(self):
        return self.post(self.admin, f"/admin/lawyers/{self.profile}/unverify")

    def status(self, request_id) -> str | None:
        with Session(self.engine) as db:
            return db.scalar(select(Request.status).where(Request.id == request_id))

    def meet(self, name: str, first, second, *, at: tuple[str, ...], hold=0.0):
        """Run ``first`` (the call whose path ends in ``name``) up to the
        statement ``at``, then ``second`` until it waits for a lock, then both
        to the end. Returns both responses."""
        results = {}
        other = threading.Thread(
            target=lambda: results.update(second=second()), daemon=True
        )

        def start_the_other() -> None:
            other.start()
            self.blocked = False
            with self.engine.connect() as conn:
                while other.is_alive() and not self.blocked:
                    self.blocked = bool(conn.scalar(WAITING))
                    conn.rollback()
                    time.sleep(0.01)
            time.sleep(hold)

        self.pauses[name] = (at, start_the_other)
        # Whatever the first call reads after its commit may be gone by then.
        self.after_commit[name] = lambda: other.join(timeout=15)
        results["first"] = first()
        assert not self.pauses, f"{name} never ran {at}"
        other.join(timeout=15)
        assert not other.is_alive()
        return results["first"], results["second"]


@pytest.fixture
def calls(engine, people):
    def user(who: str = Header(), db: Session = Depends(get_db)) -> User:
        return db.get(User, uuid.UUID(who))

    with TestClient(app, raise_server_exceptions=False) as http:
        calls = Calls(engine, http, people)
        app.dependency_overrides[get_db] = calls.session
        app.dependency_overrides[get_current_user] = user
        event.listen(engine, "after_cursor_execute", calls.on_statement)
        yield calls
        event.remove(engine, "after_cursor_execute", calls.on_statement)
        app.dependency_overrides.clear()
    assert calls.blocked, "the two calls did not meet"


# --- How often a client can send ----------------------------------------------------


def _earlier(calls, *ages: timedelta, profile=None, status="cancelled") -> None:
    """Requests this client already sent, ``ages`` ago by the database's clock."""
    with Session(calls.engine) as db:
        now = db.scalar(select(func.now())).replace(tzinfo=None)
        db.add_all(
            Request(
                client_id=calls.client,
                lawyer_id=profile or calls.profile,
                status=status,
                created_at=now - age,
            )
            for age in ages
        )
        db.commit()


def _refused(resp, code: str) -> int:
    """It is the documented 429. Returns the seconds to wait."""
    assert resp.status_code == 429, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == code
    assert detail["message_ar"].strip()
    assert detail["retryable"] is False
    assert resp.headers["Retry-After"] == str(detail["retry_after_seconds"])
    return detail["retry_after_seconds"]


def _sent_to(calls, lawyer) -> tuple[int, int]:
    """(requests of this client, notifications of this lawyer)"""
    with Session(calls.engine) as db:
        return (
            db.scalar(
                select(func.count())
                .select_from(Request)
                .where(Request.client_id == calls.client)
            ),
            db.scalar(
                select(func.count())
                .select_from(Notification)
                .where(Notification.user_id == lawyer)
            ),
        )


def test_scrum_575_send_and_cancel_cannot_be_looped(calls) -> None:
    for _ in range(3):
        assert calls.act("cancel", calls.sent()).status_code == 200
    before = _sent_to(calls, calls.lawyer)

    wait = _refused(calls.send(), "lawyer_request_limit")

    assert DAY - 60 < wait <= DAY
    assert _sent_to(calls, calls.lawyer) == before == (3, 6)
    # Another lawyer is still fine.
    calls.sent(profile=calls.new_lawyer()[1])


@pytest.mark.parametrize("status", ["accepted", "declined", "expired", "cancelled"])
def test_scrum_575_every_request_counts_however_it_ended(calls, status) -> None:
    _earlier(calls, *[timedelta(hours=1)] * 2, status=status)
    calls.sent()  # the third

    second_intake = calls.people.intake(calls.client)

    _refused(calls.send(intake=second_intake), "lawyer_request_limit")


def test_scrum_575_ten_requests_a_day_to_any_lawyers(calls) -> None:
    others = [calls.new_lawyer()[1] for _ in range(4)]
    for profile in others[:3]:
        _earlier(calls, *[timedelta(hours=2)] * 3, profile=profile)
    calls.sent()  # the tenth

    wait = _refused(
        calls.send(intake=calls.people.intake(calls.client), profile=others[3]),
        "client_request_limit",
    )

    assert abs(wait - 22 * 3600) < 60


@pytest.mark.parametrize(
    "ages, wait_hours",
    [
        ([23, 5, 1], 1),  # the oldest one leaves first
        ([23, 22, 5, 1], 2),  # one over the limit: two have to leave
        ([25, 5, 1], None),
        ([24, 5, 1], None),
    ],
)
def test_scrum_575_the_day_moves_with_the_clock(calls, ages, wait_hours) -> None:
    _earlier(calls, *[timedelta(hours=h) for h in ages])
    resp = calls.send()
    if wait_hours is None:
        assert resp.status_code == 201, resp.text
    else:
        wait = _refused(resp, "lawyer_request_limit")
        assert abs(wait - wait_hours * 3600) < 60


def test_scrum_575_waits_for_both_limits(calls) -> None:
    """Retry-After is when this same request can go through."""
    _earlier(calls, *[timedelta(hours=1)] * 3)
    _earlier(calls, *[timedelta(hours=20)] * 7, profile=calls.new_lawyer()[1])

    wait = _refused(calls.send(), "client_request_limit")

    assert abs(wait - 23 * 3600) < 60


def test_scrum_575_another_client_has_their_own_limit(calls) -> None:
    _earlier(calls, *[timedelta(hours=1)] * 3)
    calls.client = calls.people("client")
    calls.sent(intake=calls.people.intake(calls.client))


def test_scrum_575_a_conflict_is_reported_before_the_limit(calls) -> None:
    _earlier(calls, *[timedelta(hours=1)] * 2)
    calls.sent()
    assert calls.send().status_code == 409  # it is already with this lawyer


@pytest.mark.parametrize(
    "name, code",
    [
        ("REQUEST_LIMIT_PER_LAWYER", "lawyer_request_limit"),
        ("REQUEST_LIMIT_PER_CLIENT", "client_request_limit"),
    ],
)
def test_scrum_575_limits_come_from_the_settings(calls, monkeypatch, name, code):
    monkeypatch.setenv(name, "1")
    get_settings.cache_clear()
    try:
        calls.act("cancel", calls.sent())
        _refused(calls.send(), code)
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()


@pytest.mark.parametrize("limit", ["lawyer", "client"])
def test_scrum_575_two_sends_at_once_cannot_both_take_the_last_place(
    calls, limit
) -> None:
    """Different intakes, so nothing else makes one wait for the other."""
    _earlier(calls, *[timedelta(hours=1)] * 2)
    if limit == "client":
        for _ in range(2):
            _earlier(calls, *[timedelta(hours=1)] * 3, profile=calls.new_lawyer()[1])
        _earlier(calls, timedelta(hours=1), profile=calls.new_lawyer()[1])
    other_intake = calls.people.intake(calls.client)
    other_lawyer = calls.profile if limit == "lawyer" else calls.new_lawyer()[1]

    first, second = calls.meet(
        "send",
        calls.send,
        lambda: calls.send(intake=other_intake, profile=other_lawyer),
        at=("INSERT INTO requests",),
    )

    assert first.status_code == 201, first.text
    _refused(second, f"{limit}_request_limit")


# --- A request changes while one side deletes their data ------------------------------

ACTIONS = {"cancel": "cancelled", "accept": "accepted", "decline": "declined"}
SIDES = ["lawyer", "client"]
LOCKS_USER = ("FROM users", "FOR UPDATE")
LOCKS_REQUEST = ("FROM requests", "FOR UPDATE")
LOCKS_INTAKE = ("FROM workflows", "FOR UPDATE")


# Whoever waits first is the one PostgreSQL fails in a deadlock: with a hold that
# was the deletion, without it the other call.
@pytest.mark.parametrize("hold", [0, 1.3])
@pytest.mark.parametrize("deletes", SIDES)
@pytest.mark.parametrize("action", ACTIONS)
def test_scrum_575_deletion_first(calls, action, deletes, hold) -> None:
    request_id = calls.sent()
    user_id = getattr(calls, deletes)

    deletion, answer = calls.meet(
        "delete-data",
        lambda: calls.delete(user_id),
        lambda: calls.act(action, request_id),
        at=LOCKS_USER,
        hold=hold,
    )

    assert deletion.status_code == 200, deletion.text
    final = "declined" if deletes == "lawyer" else None  # a client's are deleted
    assert calls.status(request_id) == final
    assert answer.status_code == 409, answer.text
    detail = answer.json()["detail"]
    if (action, deletes) == ("accept", "lawyer"):  # they are no longer verified
        assert detail["code"] == "lawyer_not_verified"
    else:
        assert detail == f"This request is already {final or 'deleted'}"
    with Session(calls.engine) as db:
        assert db.get(User, user_id).deleted_at is not None


@pytest.mark.parametrize("deletes", SIDES)
@pytest.mark.parametrize("action", ACTIONS)
def test_scrum_575_action_first(calls, action, deletes) -> None:
    request_id = calls.sent()

    answer, deletion = calls.meet(
        action,
        lambda: calls.act(action, request_id),
        lambda: calls.delete(getattr(calls, deletes)),
        at=LOCKS_REQUEST,
    )

    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == ACTIONS[action]
    if (action, deletes) == ("accept", "lawyer"):  # a rule, not a clash
        assert deletion.status_code == 409
        assert deletion.json()["detail"]["code"] == "open_cases"
    else:
        assert deletion.status_code == 200, deletion.text


@pytest.mark.parametrize("deletes", SIDES)
def test_scrum_575_send_during_a_deletion(calls, deletes) -> None:
    deletion, sent = calls.meet(
        "delete-data",
        lambda: calls.delete(getattr(calls, deletes)),
        calls.send,
        at=LOCKS_USER,
    )
    assert deletion.status_code == 200, deletion.text
    assert sent.status_code == 404, sent.text


@pytest.mark.parametrize("deletes", SIDES)
def test_scrum_575_deletion_during_a_send(calls, deletes) -> None:
    sent, deletion = calls.meet(
        "send",
        calls.send,
        lambda: calls.delete(getattr(calls, deletes)),
        at=LOCKS_INTAKE,
    )
    assert sent.status_code == 201, sent.text
    assert deletion.status_code == 200, deletion.text
    # The deletion saw the new request.
    assert calls.status(uuid.UUID(sent.json()["id"])) == (
        "declined" if deletes == "lawyer" else None
    )


@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("first, at", [(0, LOCKS_USER), (1, LOCKS_REQUEST)])
def test_scrum_575_both_sides_delete_at_once(calls, first, at, closed) -> None:
    """They share the lawyer's notifications too, also of a closed request."""
    request_id = calls.sent()
    if closed:
        calls.act("cancel", request_id)
    both = [calls.client, calls.lawyer]
    answers = calls.meet(
        "delete-data",
        lambda: calls.delete(both[first]),
        lambda: calls.delete(both[1 - first]),
        at=at,
    )
    assert [a.status_code for a in answers] == [200, 200]


@pytest.mark.parametrize("deletes", SIDES)
@pytest.mark.parametrize("first", ["unverify", "delete-data"])
def test_scrum_575_unverify_during_a_deletion(calls, first, deletes) -> None:
    calls.sent()
    both = [calls.unverify, lambda: calls.delete(getattr(calls, deletes))]
    if first == "delete-data":
        both.reverse()
    answers = calls.meet(
        first, *both, at=LOCKS_REQUEST if first == "unverify" else LOCKS_USER
    )
    assert [a.status_code for a in answers] == [200, 200]


# --- What others write about a client who is deleting their data (SCRUM-560) ----------

SECRET = "نص خاص بالعميل"  # in every row these tests write
CLEARS_NOTES = ("UPDATE credit_ledger",)
UNLINKS_ACCOUNT = ("UPDATE credit_accounts", "user_id")


def _grant(calls, note=SECRET, amount=5):
    return calls.post(
        calls.admin,
        "/admin/credits/grant",
        {"user_id": str(calls.client), "amount": amount, "note": note},
    )


def _chat(calls):
    return calls.post(calls.client, "/client/chat", {"question": SECRET})


def _start_intake(calls):
    messages = [
        {"role": "user", "content": SECRET},
        {"role": "assistant", "content": "إجابة"},
    ]
    return calls.post(calls.client, "/client/intakes", {"messages": messages})


def _rename(calls):
    return calls.http.patch(
        "/me/account", json={"full_name": SECRET}, headers={"who": str(calls.client)}
    )


def _left_behind(calls) -> list[str]:
    """Where the client's text can still be read. Notes are found by their text:
    the deletion takes the client's id off the credit account."""
    with calls.engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT 'note' FROM credit_ledger WHERE note = :t "
                "UNION ALL SELECT 'message' FROM messages WHERE content = :t "
                "UNION ALL SELECT 'intake' FROM workflows "
                "WHERE state::text LIKE '%' || :t || '%' "
                "UNION ALL SELECT 'name' FROM users WHERE full_name = :t"
            ),
            {"t": SECRET},
        )
        return list(rows.scalars())


def _ledger(calls, account_id) -> tuple[int, list[tuple[str, int]]]:
    """(balance, sorted [(reason, delta)]) once the ledger adds up."""
    with Session(calls.engine) as db:
        account = db.get(CreditAccount, account_id)
        assert account.user_id is None
        rows = db.execute(
            select(CreditLedger.reason, CreditLedger.delta).where(
                CreditLedger.account_id == account_id
            )
        ).all()
    assert sum(delta for _, delta in rows) == account.balance
    return account.balance, sorted(tuple(r) for r in rows)


@pytest.fixture
def credits(calls):
    """The client's credit account; its rows are removed afterwards."""
    with Session(calls.engine) as db:
        before = set(db.scalars(select(CreditAccount.id)))
    assert _grant(calls, note=None, amount=1).status_code == 200
    with Session(calls.engine) as db:
        yield db.scalar(
            select(CreditAccount.id).where(CreditAccount.user_id == calls.client)
        )
        db.rollback()
        # The ledger is append-only: only a superuser's test can empty it.
        db.execute(text("ALTER TABLE credit_ledger DISABLE TRIGGER USER"))
        new = CreditAccount.id.not_in(before)
        accounts = select(CreditAccount.id).where(new)
        db.execute(delete(CreditLedger).where(CreditLedger.account_id.in_(accounts)))
        db.execute(delete(CreditAccount).where(new))
        db.execute(text("ALTER TABLE credit_ledger ENABLE TRIGGER USER"))
        db.commit()


@pytest.mark.parametrize("hold", [0, 1.3])
def test_scrum_560_a_note_written_just_before_the_deletion(
    calls, credits, hold
) -> None:
    """The grant is not committed yet when the deletion starts."""
    granted, deletion = calls.meet(
        "grant",
        lambda: _grant(calls),
        lambda: calls.delete(calls.client),
        at=("INSERT INTO credit_ledger",),
        hold=hold,
    )

    assert (granted.status_code, deletion.status_code) == (200, 200)
    assert _left_behind(calls) == []
    # The grant itself stays in the books, without its note.
    allowance = get_settings().credits_account_monthly
    assert _ledger(calls, credits) == (
        allowance + 6,
        [("admin_grant", 1), ("admin_grant", 5), ("monthly_grant", allowance)],
    )
    assert deletion.json()["counts"]["credit_notes_cleared"] == 1


@pytest.mark.parametrize("hold", [0, 1.3])
@pytest.mark.parametrize("at", [LOCKS_USER, CLEARS_NOTES, UNLINKS_ACCOUNT])
def test_scrum_560_a_note_written_during_the_deletion(calls, credits, at, hold) -> None:
    deletion, granted = calls.meet(
        "delete-data",
        lambda: calls.delete(calls.client),
        lambda: _grant(calls),
        at=at,
        hold=hold,
    )

    assert deletion.status_code == 200, deletion.text
    assert _left_behind(calls) == []
    assert granted.status_code == 404, granted.text
    allowance = get_settings().credits_account_monthly
    assert _ledger(calls, credits)[0] == allowance + 1  # nothing was granted
    with Session(calls.engine) as db:  # and no new account for a deleted client
        assert not db.scalar(
            select(CreditAccount.id).where(CreditAccount.user_id == calls.client)
        )


@pytest.mark.parametrize("write", [_chat, _start_intake, _rename])
def test_scrum_560_a_client_writes_during_their_deletion(calls, credits, write) -> None:
    """Another tab: the request signed in just before the deletion."""
    deletion, written = calls.meet(
        "delete-data",
        lambda: calls.delete(calls.client),
        lambda: write(calls),
        at=LOCKS_USER,
    )

    assert deletion.status_code == 200, deletion.text
    assert _left_behind(calls) == []
    assert written.status_code == 401, written.text


@pytest.mark.parametrize("path", ["/client/chat", "/client/chat/stream"])
def test_scrum_560_a_deletion_between_the_charge_and_the_question(
    calls, credits, path
) -> None:
    deletions = []

    def deleted_first(*args):
        deletions.append(calls.delete(calls.client).status_code)
        return start_chat(*args)

    with (
        patch("services.rag.chat._start", deleted_first),
        patch("app.client.router.report_error") as reported,
    ):
        asked = calls.post(calls.client, path, {"question": SECRET})

    assert deletions == [200]
    assert asked.status_code == 401, asked.text
    assert asked.json() == {"detail": "Could not validate credentials"}
    reported.assert_not_called()
    assert _left_behind(calls) == []


@pytest.mark.parametrize(
    "path, write, at",
    [
        ("intakes", _start_intake, ("INSERT INTO messages",)),
        ("account", _rename, ("UPDATE users", "full_name")),
    ],
)
def test_scrum_560_a_deletion_while_the_client_writes(
    calls, credits, path, write, at
) -> None:
    """The deletion waits, then deletes what was just written. (The write itself
    may answer 500: what it goes on with after its commit is gone.)"""
    _, deletion = calls.meet(
        path, lambda: write(calls), lambda: calls.delete(calls.client), at=at
    )

    assert deletion.status_code == 200, deletion.text
    assert _left_behind(calls) == []


# The chat route charges and gives back on the event loop, where a pause would
# stop the deletion too: these are its steps, each in its own transaction.
CHAT_STEPS = {
    "charge": (
        lambda db, who: consume_credit(db, who, "second"),
        ("UPDATE credit_accounts",),
        -1,
    ),
    "save the question": (
        lambda db, who: start_chat(db, who.user_id, None, SECRET),
        ("INSERT INTO messages",),
        0,
    ),
    "keep the charge": (
        lambda db, who: keep_charge(db, who, "first", attempt="question:first"),
        ("UPDATE credit_accounts",),
        0,
    ),
    "give it back": (
        lambda db, who: refund_credit(db, who, "first"),
        ("UPDATE credit_accounts",),
        1,
    ),
}


@pytest.mark.parametrize("hold", [0, 1.3])
@pytest.mark.parametrize("step", CHAT_STEPS)
def test_scrum_560_a_deletion_while_the_client_asks(calls, credits, step, hold) -> None:
    run, at, change = CHAT_STEPS[step]
    who = Subject.user(calls.client)
    with Session(calls.engine) as db:
        before = consume_credit(db, who, "first").balance
        db.commit()

    def ask() -> None:
        with calls.engine.connect() as conn, Session(conn) as db:
            conn.info["call"] = "chat"
            run(db, who)
            db.commit()
            conn.info.pop("call")

    _, deletion = calls.meet(
        "chat", ask, lambda: calls.delete(calls.client), at=at, hold=hold
    )

    assert deletion.status_code == 200, deletion.text
    assert _left_behind(calls) == []
    assert _ledger(calls, credits)[0] == before + change


# --- What a lawyer saves about themselves while deleting their data (SCRUM-560) -------


@pytest.fixture
def lawyer(calls, tmp_path):
    """An empty profile that may still be edited, and a store for the documents."""
    store = EncryptedVerificationStore(tmp_path, secret="x" * 32)
    app.dependency_overrides[get_verification_store] = lambda: store
    calls.store = store
    with Session(calls.engine) as db:
        profile = db.get(LawyerProfile, calls.profile)
        profile.verified = False
        profile.verification_status = "not_submitted"
        for name in PROFILE_CLEARED:
            setattr(profile, name, None)
        user = db.get(User, calls.lawyer)
        user.full_name = user.phone = None
        starts = db.scalar(select(func.now())).replace(tzinfo=None)
        block = AvailabilityBlock(
            lawyer_id=profile.id, starts_at=starts, ends_at=starts + timedelta(days=1)
        )
        db.add(block)
        db.commit()
        calls.block = block.id
    return calls.lawyer


JPEG = b"\xff\xd8\xff\xe0an ID card"


def _time_off() -> dict:
    now = datetime.now(UTC)
    return {
        "start_at": now.isoformat(),
        "end_at": (now + timedelta(hours=1)).isoformat(),
        "reason": SECRET,
    }


# name -> (method, path, body, the statement after which it holds its locks)
LAWYER_WRITES = {
    "profile": (
        "PATCH",
        "/lawyer/profile",
        lambda: {
            "json": {
                "full_name": SECRET,
                "bio": SECRET,
                "city": "طنطا",
                "bar_card_number": "12345",
            }
        },
        ("UPDATE lawyer_profiles",),
    ),
    "account": (
        "PATCH",
        "/me/account",
        lambda: {"json": {"full_name": SECRET, "phone": "01012345678"}},
        ("UPDATE users", "phone"),
    ),
    "time off": (
        "POST",
        "/lawyer/availability/blocks",
        lambda: {"json": _time_off()},
        ("INSERT INTO availability_blocks",),
    ),
    "end time off": (
        "DELETE",
        "/lawyer/availability/blocks/{block}",
        dict,
        ("DELETE FROM availability_blocks",),
    ),
    "weekly hours": (
        "PUT",
        "/lawyer/availability/slots",
        lambda: {"json": {"slots": [{"weekday": 0, "start": "09:00", "end": "10:00"}]}},
        ("INSERT INTO availability_slots",),
    ),
    "ID document": (
        "PUT",
        "/lawyer/verification/documents/id_front",
        lambda: {"content": JPEG, "headers": {"Content-Type": "image/jpeg"}},
        ("FROM lawyer_profiles", "FOR UPDATE"),
    ),
}


def _lawyer_write(calls, name):
    """(the last part of its path, the call, the statement to stop it at)"""
    method, path, body, at = LAWYER_WRITES[name]
    path = path.format(block=calls.block)

    def write():
        kwargs = body()
        headers = {"who": str(calls.lawyer), **kwargs.pop("headers", {})}
        return calls.http.request(method, path, headers=headers, **kwargs)

    return path.rsplit("/", 1)[1], write, at


def _lawyer_left_behind(calls) -> list[str]:
    with Session(calls.engine) as db:
        user = db.get(User, calls.lawyer)
        profile = db.get(LawyerProfile, calls.profile)
        assert user.deleted_at is not None
        left = [n for n in ("full_name", "phone") if getattr(user, n) is not None]
        left += [n for n in PROFILE_CLEARED if getattr(profile, n) is not None]
        for model in (AvailabilityBlock, AvailabilitySlot):
            if db.scalar(select(model.id).where(model.lawyer_id == profile.id)):
                left.append(model.__tablename__)
    return left + [
        k for k, there in calls.store.present(calls.profile).items() if there
    ]


@pytest.mark.parametrize("hold", [0, 1.3])
@pytest.mark.parametrize("name", LAWYER_WRITES)
def test_scrum_560_a_lawyer_writes_just_before_their_deletion(
    calls, lawyer, name, hold
) -> None:
    path, write, at = _lawyer_write(calls, name)

    _, deletion = calls.meet(
        path, write, lambda: calls.delete(lawyer), at=at, hold=hold
    )

    assert deletion.status_code == 200, deletion.text
    assert _lawyer_left_behind(calls) == []


@pytest.mark.parametrize("hold", [0, 1.3])
@pytest.mark.parametrize("at", [LOCKS_USER, ("DELETE FROM availability_blocks",)])
@pytest.mark.parametrize("name", LAWYER_WRITES)
def test_scrum_560_a_lawyer_writes_during_their_deletion(
    calls, lawyer, name, at, hold
) -> None:
    _, write, _ = _lawyer_write(calls, name)

    deletion, written = calls.meet(
        "delete-data", lambda: calls.delete(lawyer), write, at=at, hold=hold
    )

    assert deletion.status_code == 200, deletion.text
    assert _lawyer_left_behind(calls) == []
    assert written.status_code == 401, written.text
