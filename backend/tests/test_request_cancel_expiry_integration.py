"""Cancelling and expiring lawyer requests (SCRUM-575), against PostgreSQL.

The client cancels a ``sent`` request; the expiry job closes the ones no lawyer
answered in time. Covers ownership, final states, the audit event and
notifications, re-sending the same summary, what the lawyer can still read, and
(with real commits) the races with a lawyer's accept and with a data deletion.
"""

import json
import os
import threading
import time
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from services.audit.timeline import SYSTEM_ACTOR_ID
from services.requests import expiry
from services.requests.expiry import expire_requests
from services.requests.service import accept_request, transition_request
from services.requests.states import InvalidRequestTransitionError
from services.security.deletion import delete_user_personal_data
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.db.models import AuditEvent, Case, LawyerProfile, Notification, Request, User
from app.db.session import get_db
from app.main import app
from scripts import expire_requests as script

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

from test_request_send_integration import (  # noqa: E402
    _cleanup,
    _intake,
    _lawyer,
    _send,
    _user,
)

LIMIT = timedelta(hours=48)
FINAL = ["accepted", "declined", "expired", "cancelled"]


@pytest.fixture(scope="module")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(
        url, pool_pre_ping=True, connect_args={"options": "-c timezone=UTC"}
    )
    if "requests" not in inspect(engine).get_table_names():
        pytest.fail("Table 'requests' missing; run alembic upgrade head", pytrace=False)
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
    """Yields (client, act_as) using the real DB session."""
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

    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, act_as
    finally:
        app.dependency_overrides.clear()


def _sent(api, db):
    """An approved intake sent to a lawyer: (owner, intake, lawyer user, request id)."""
    client, act_as = api
    owner = _user(db, name="سارة العميلة")
    wf = _intake(db, owner)
    profile = _lawyer(db)
    act_as(owner)
    resp = _send(client, wf, profile)
    assert resp.status_code == 201
    return owner, wf, db.get(User, profile.user_id), uuid.UUID(resp.json()["id"])


def _age(db: Session, request_id: uuid.UUID, age: timedelta) -> None:
    """Make the request ``age`` old by the database's clock."""
    now = db.scalar(select(func.now())).replace(tzinfo=None)
    db.get(Request, request_id).created_at = now - age
    db.commit()


def _stored(db: Session, request_id: uuid.UUID) -> Request:
    db.expire_all()
    return db.get(Request, request_id)


def _cancel(client, request_id):
    return client.post(f"/client/requests/{request_id}/cancel")


def _event(db: Session, request_id: uuid.UUID, action: str) -> AuditEvent:
    """The one event with this action (fails if there are none or several)."""
    (event,) = db.scalars(
        select(AuditEvent).where(
            AuditEvent.request_id == request_id, AuditEvent.action == action
        )
    ).all()
    return event


def _types(db: Session, user: User) -> list[str]:
    return sorted(
        db.scalars(select(Notification.type).where(Notification.user_id == user.id))
    )


# --- POST /client/requests/{id}/cancel --------------------------------------------


def test_scrum_575_client_cancels_a_sent_request(api, db) -> None:
    client, _ = api
    owner, _, lawyer, request_id = _sent(api, db)

    resp = _cancel(client, request_id)

    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"
    assert resp.json() == client.get(f"/client/requests/{request_id}").json()
    assert _stored(db, request_id).status == "cancelled"
    event = _event(db, request_id, "request.cancelled")
    assert event.actor_id == owner.id
    assert (event.before, event.after) == (
        {"status": "sent"},
        {"status": "cancelled"},
    )
    assert _types(db, lawyer) == ["request_cancelled", "request_received"]
    assert _types(db, owner) == []  # never the actor


@pytest.mark.parametrize("status", FINAL)
def test_scrum_575_only_a_sent_request_can_be_cancelled(api, db, status) -> None:
    client, _ = api
    _, _, lawyer, request_id = _sent(api, db)
    _stored(db, request_id).status = status
    db.commit()

    resp = _cancel(client, request_id)

    assert resp.status_code == 409
    assert resp.json() == {"detail": f"This request is already {status}"}
    assert _stored(db, request_id).status == status
    assert _types(db, lawyer) == ["request_received"]


def test_scrum_575_cancel_ownership_and_roles(api, db) -> None:
    client, act_as = api
    owner, _, lawyer, request_id = _sent(api, db)

    act_as(_user(db))  # another client
    assert _cancel(client, request_id).status_code == 403
    act_as(lawyer)  # the lawyer it was sent to
    assert _cancel(client, request_id).status_code == 403
    act_as(_user(db, role="admin"))
    assert _cancel(client, request_id).status_code == 403
    act_as(owner)
    assert _cancel(client, uuid.uuid4()).status_code == 404

    assert _stored(db, request_id).status == "sent"


# --- The expiry job ----------------------------------------------------------------


def test_scrum_575_unanswered_request_expires_at_the_limit(api, db) -> None:
    owner, _, lawyer, request_id = _sent(api, db)
    _age(db, request_id, LIMIT)

    result = expire_requests(db, after=LIMIT)

    assert (result.expired, result.retry_later, result.failed) == (1, 0, 0)
    assert _stored(db, request_id).status == "expired"
    event = _event(db, request_id, "request.expired")
    assert event.actor_id == SYSTEM_ACTOR_ID
    assert (event.before, event.after) == ({"status": "sent"}, {"status": "expired"})
    assert _types(db, owner) == ["request_expired"]
    assert _types(db, lawyer) == ["request_expired", "request_received"]


def test_scrum_575_a_request_just_under_the_limit_stays(api, db) -> None:
    owner, _, _, request_id = _sent(api, db)
    _age(db, request_id, LIMIT - timedelta(seconds=1))

    assert expire_requests(db, after=LIMIT).expired == 0
    assert _stored(db, request_id).status == "sent"
    assert _types(db, owner) == []


@pytest.mark.parametrize("status", FINAL)
def test_scrum_575_closed_requests_never_expire(api, db, status) -> None:
    owner, _, _, request_id = _sent(api, db)
    _stored(db, request_id).status = status
    _age(db, request_id, LIMIT * 10)

    assert expire_requests(db, after=LIMIT).expired == 0
    assert _stored(db, request_id).status == status
    assert _types(db, owner) == []


def test_scrum_575_dry_run_counts_and_changes_nothing(api, db) -> None:
    owner, _, _, request_id = _sent(api, db)
    _age(db, request_id, LIMIT)

    result = expire_requests(db, after=LIMIT, dry_run=True)

    assert result.expired == 1
    assert _stored(db, request_id).status == "sent"
    assert _types(db, owner) == []


def test_scrum_575_a_second_run_changes_nothing(api, db) -> None:
    owner, _, _, request_id = _sent(api, db)
    _age(db, request_id, LIMIT)
    expire_requests(db, after=LIMIT)

    assert expire_requests(db, after=LIMIT).expired == 0
    _event(db, request_id, "request.expired")  # still exactly one
    assert _types(db, owner) == ["request_expired"]


def test_scrum_575_lawyer_can_accept_late_until_the_job_runs(api, db) -> None:
    client, act_as = api
    _, _, lawyer, request_id = _sent(api, db)
    _age(db, request_id, LIMIT * 2)
    act_as(lawyer)

    assert client.post(f"/lawyer/requests/{request_id}/accept").status_code == 200
    assert expire_requests(db, after=LIMIT).expired == 0
    assert _stored(db, request_id).status == "accepted"


# --- After it closed: another lawyer, and what the first one still sees -------------


def _close(api, db, request_id: uuid.UUID, how: str, owner: User, lawyer: User) -> None:
    client, act_as = api
    if how == "expired":
        _age(db, request_id, LIMIT)
        assert expire_requests(db, after=LIMIT).expired == 1
        return
    act_as(owner if how == "cancelled" else lawyer)
    url = {
        "cancelled": f"/client/requests/{request_id}/cancel",
        "accepted": f"/lawyer/requests/{request_id}/accept",
        "declined": f"/lawyer/requests/{request_id}/decline",
    }[how]
    assert client.post(url).status_code == 200


@pytest.mark.parametrize("how", ["cancelled", "expired"])
def test_scrum_575_same_summary_can_go_to_another_lawyer(api, db, how) -> None:
    client, act_as = api
    owner, wf, lawyer, request_id = _sent(api, db)
    _close(api, db, request_id, how, owner, lawyer)
    _age(db, request_id, timedelta(minutes=5))  # one transaction, one now()
    act_as(owner)

    resp = _send(client, wf, _lawyer(db))

    assert resp.status_code == 201
    second = _stored(db, uuid.UUID(resp.json()["id"]))
    assert second.summary == _stored(db, request_id).summary


@pytest.mark.parametrize(
    ("how", "suggested"), [("cancelled", True), ("expired", False)]
)
def test_scrum_575_who_is_suggested_again(api, db, how, suggested) -> None:
    """A lawyer who let it expire is left out of the suggestions for this
    intake; sending to them directly still works."""
    client, act_as = api
    owner, wf, lawyer, request_id = _sent(api, db)
    profile = db.scalar(select(LawyerProfile).where(LawyerProfile.user_id == lawyer.id))
    other = _lawyer(db)
    _close(api, db, request_id, how, owner, lawyer)
    _age(db, request_id, timedelta(minutes=5))
    act_as(owner)

    resp = client.get(f"/client/intakes/{wf.id}/lawyers")

    ids = {item["id"] for item in resp.json()["lawyers"]}
    assert str(other.id) in ids
    assert (str(profile.id) in ids) is suggested
    assert _send(client, wf, profile).status_code == 201


@pytest.mark.parametrize(
    ("how", "readable"),
    [("cancelled", False), ("expired", False), ("declined", False), ("accepted", True)],
)
def test_scrum_575_what_the_lawyer_can_read_after_it_closed(
    api, db, how, readable
) -> None:
    client, act_as = api
    owner, wf, lawyer, request_id = _sent(api, db)
    summary = _stored(db, request_id).summary
    _close(api, db, request_id, how, owner, lawyer)
    act_as(lawyer)

    one = client.get(f"/lawyer/requests/{request_id}").json()
    (listed,) = client.get("/lawyer/requests").json()
    (filtered,) = client.get("/lawyer/requests", params={"status": how}).json()

    assert one == listed == filtered
    assert one["status"] == how
    assert one["summary"] == (summary if readable else None)
    audit = json.dumps(
        [
            client.get("/audit", params={"request_id": str(request_id)}).json(),
            client.get(
                "/audit/timeline", params={"request_id": str(request_id)}
            ).json(),
        ],
        ensure_ascii=False,
    )
    assert "فصلني صاحب العمل" not in audit  # the summary's facts
    # Hidden from the lawyer only: the row and the client's view keep it.
    assert _stored(db, request_id).summary == summary
    act_as(owner)
    assert client.get(f"/client/requests/{request_id}").json()["summary"] == summary


# --- Concurrency (real commits) -----------------------------------------------------


@pytest.fixture
def committed(test_engine):
    """Yields make() -> (owner, lawyer profile, request id): a request overdue by
    an hour, really committed. Everything is removed afterwards."""
    users: set[uuid.UUID] = set()
    intakes: set[uuid.UUID] = set()

    def make():
        with Session(test_engine, expire_on_commit=False) as setup:
            owner = _user(setup)
            wf = _intake(setup, owner)
            profile = _lawyer(setup)
            req = Request(
                client_id=owner.id,
                lawyer_id=profile.id,
                intake_id=wf.id,
                conversation_id=wf.conversation_id,
                status="sent",
            )
            setup.add(req)
            setup.commit()
            _age(setup, req.id, LIMIT + timedelta(hours=1))
        users.update({owner.id, profile.user_id})
        intakes.add(wf.id)
        return owner, profile, req.id

    yield make
    _cleanup(test_engine, users, intakes)


def _outcome(engine, request_id: uuid.UUID) -> tuple[str, list[str], int]:
    """(status, audit actions, number of cases)."""
    with Session(engine) as check:
        return (
            check.get(Request, request_id).status,
            sorted(
                check.scalars(
                    select(AuditEvent.action).where(AuditEvent.request_id == request_id)
                )
            ),
            len(check.scalars(select(Case).where(Case.request_id == request_id)).all()),
        )


ACCEPTED = ("accepted", ["case.created", "request.accepted"], 1)


def _run(*workers) -> None:
    threads = [threading.Thread(target=w) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads)


@pytest.mark.parametrize("first", ["accept", "cancel"])
def test_scrum_575_concurrent_accept_and_cancel_one_wins(
    test_engine, committed, first
) -> None:
    owner, profile, request_id = committed()
    results: dict[str, str] = {}
    locked = threading.Event()

    def worker(name: str, act) -> None:
        with Session(test_engine) as session:
            row = session.get(Request, request_id)  # both saw "sent"
            if name != first:
                assert locked.wait(10)
            try:
                act(session, row)
                locked.set()
                time.sleep(0.3)  # hold the row lock while the other one waits
                session.commit()
                results[name] = "won"
            except InvalidRequestTransitionError:
                session.rollback()
                results[name] = "conflict"

    _run(
        lambda: worker(
            "accept", lambda s, r: accept_request(s, r, actor_id=profile.user_id)
        ),
        lambda: worker(
            "cancel", lambda s, r: transition_request(s, r, "cancelled", owner.id)
        ),
    )

    second = "cancel" if first == "accept" else "accept"
    assert results == {first: "won", second: "conflict"}
    assert _outcome(test_engine, request_id) == (
        ACCEPTED if first == "accept" else ("cancelled", ["request.cancelled"], 0)
    )


@pytest.mark.parametrize("first", ["accept", "expire"])
def test_scrum_575_concurrent_accept_and_expiry_one_wins(
    test_engine, committed, monkeypatch, first
) -> None:
    _, profile, request_id = committed()
    results: dict[str, object] = {}
    locked = threading.Event()

    def held_transition(*args, **kwargs):
        done = transition_request(*args, **kwargs)
        locked.set()
        time.sleep(0.3)  # hold the row lock while the accept waits
        return done

    monkeypatch.setattr(expiry, "transition_request", held_transition)

    def accept() -> None:
        with Session(test_engine) as session:
            row = session.get(Request, request_id)
            if first == "expire":
                assert locked.wait(10)
            try:
                accept_request(session, row, actor_id=profile.user_id)
                locked.set()
                time.sleep(0.3)
                session.commit()
                results["accept"] = "won"
            except InvalidRequestTransitionError:
                session.rollback()
                results["accept"] = "conflict"

    def expire() -> None:
        with Session(test_engine) as session:
            if first == "accept":
                assert locked.wait(10)
            results["expired"] = expire_requests(session, after=LIMIT).expired

    _run(accept, expire)

    if first == "accept":
        assert results == {"accept": "won", "expired": 0}
        assert _outcome(test_engine, request_id) == ACCEPTED
    else:
        assert results == {"accept": "conflict", "expired": 1}
        assert _outcome(test_engine, request_id) == ("expired", ["request.expired"], 0)


def test_scrum_575_a_busy_user_row_is_retried_and_does_not_stop_the_others(
    test_engine, committed, caplog
) -> None:
    """Deleting your data locks your user row, and the expiry's notification
    needs it: that request waits for the next run, the others expire now."""
    busy_owner, _, busy_id = committed()
    _, _, other_id = committed()

    with Session(test_engine) as deletion, Session(test_engine) as job:
        deletion.get(User, busy_owner.id, with_for_update=True)
        result = expire_requests(job, after=LIMIT)
        assert (result.expired, result.retry_later, result.failed) == (1, 1, 0)
        assert _outcome(test_engine, busy_id) == ("sent", [], 0)
        assert _outcome(test_engine, other_id)[0] == "expired"
        assert "next run" in caplog.text
        assert str(busy_id) not in caplog.text
        deletion.rollback()

        assert expire_requests(job, after=LIMIT).expired == 1
    assert _outcome(test_engine, busy_id) == ("expired", ["request.expired"], 0)


def test_scrum_575_a_deadlock_with_data_deletion_never_fails_the_deletion(
    test_engine, committed, monkeypatch
) -> None:
    """The real cycle: the job holds the request and wants the user row; the
    deletion holds the user row and wants the request. The deletion waits first,
    so PostgreSQL's own deadlock check would have failed the deletion."""
    owner, _, request_id = committed()
    holds_request = threading.Event()
    results: dict[str, object] = {}

    def noted_transition(db, request, *args, **kwargs):
        holds_request.set()
        time.sleep(0.2)  # the deletion is now waiting for the request
        return transition_request(db, request, *args, **kwargs)

    monkeypatch.setattr(expiry, "transition_request", noted_transition)

    def expire() -> None:
        with Session(test_engine) as session:
            results["job"] = expire_requests(session, after=LIMIT)

    with Session(test_engine) as deletion:
        deletion.get(User, owner.id, with_for_update=True)
        job = threading.Thread(target=expire)
        job.start()
        assert holds_request.wait(10)
        delete_user_personal_data(deletion, user_id=owner.id)
        deletion.commit()
        job.join(timeout=30)

    assert (results["job"].expired, results["job"].retry_later) == (0, 1)
    with Session(test_engine) as check:
        assert check.get(Request, request_id) is None
        assert check.get(User, owner.id).deleted_at is not None


def test_scrum_575_a_request_answered_during_the_run_is_left_alone(
    test_engine, committed, monkeypatch
) -> None:
    """Accepted after the job listed it, before the job reached it."""
    made = {
        request_id: profile for _, profile, request_id in (committed(), committed())
    }
    accepted: list[uuid.UUID] = []

    def transition(db, request, *args, **kwargs):
        if not accepted:
            (other,) = set(made) - {request.id}
            with Session(test_engine) as lawyer:
                accept_request(
                    lawyer, lawyer.get(Request, other), actor_id=made[other].user_id
                )
                lawyer.commit()
            accepted.append(other)
        return transition_request(db, request, *args, **kwargs)

    monkeypatch.setattr(expiry, "transition_request", transition)

    with Session(test_engine) as job:
        result = expire_requests(job, after=LIMIT)

    assert (result.expired, result.retry_later, result.failed) == (1, 0, 0)
    assert _outcome(test_engine, accepted[0]) == ACCEPTED


def _break_one(monkeypatch, broken_id: uuid.UUID) -> None:
    def transition(db, request, *args, **kwargs):
        done = transition_request(db, request, *args, **kwargs)
        if request.id == broken_id:
            raise RuntimeError("secret detail")
        return done

    monkeypatch.setattr(expiry, "transition_request", transition)


def test_scrum_575_one_failing_request_does_not_stop_the_others(
    test_engine, committed, monkeypatch, caplog
) -> None:
    _, _, broken_id = committed()
    _, _, other_id = committed()
    _break_one(monkeypatch, broken_id)

    with Session(test_engine) as job:
        result = expire_requests(job, after=LIMIT)

    assert (result.expired, result.retry_later, result.failed) == (1, 0, 1)
    assert isinstance(result.first_error, RuntimeError)  # for error tracking
    assert _outcome(test_engine, broken_id) == ("sent", [], 0)
    assert _outcome(test_engine, other_id)[0] == "expired"
    assert "RuntimeError" in caplog.text
    assert "secret detail" not in caplog.text


# --- python -m scripts.expire_requests -----------------------------------------------


def test_scrum_575_script_dry_run_then_real(
    test_engine, committed, monkeypatch, capsys
) -> None:
    _, _, request_id = committed()
    monkeypatch.setattr(script, "get_engine", lambda: test_engine)

    def output() -> dict:
        return json.loads(capsys.readouterr().out)

    assert script.main(["--dry-run"]) == 0
    counts = {"expired": 1, "failed": 0, "retry_later": 0}
    assert output() == {"dry_run": True, **counts}
    assert _outcome(test_engine, request_id)[0] == "sent"

    assert script.main([]) == 0
    assert output() == {"dry_run": False, **counts}
    assert _outcome(test_engine, request_id)[0] == "expired"


def test_scrum_575_script_reports_a_failure_to_the_scheduler(
    test_engine, committed, monkeypatch, capsys
) -> None:
    _, _, broken_id = committed()
    _break_one(monkeypatch, broken_id)
    monkeypatch.setattr(script, "get_engine", lambda: test_engine)

    assert script.main([]) == 1
    assert json.loads(capsys.readouterr().out)["failed"] == 1


def test_scrum_575_script_uses_the_configured_hours(
    test_engine, committed, monkeypatch, capsys
) -> None:
    _, _, request_id = committed()  # 49 hours old
    monkeypatch.setattr(script, "get_engine", lambda: test_engine)
    settings = script.get_settings().model_copy(
        update={"request_expire_after_hours": 50}
    )
    monkeypatch.setattr(script, "get_settings", lambda: settings)

    assert script.main([]) == 0
    assert json.loads(capsys.readouterr().out)["expired"] == 0
    assert _outcome(test_engine, request_id)[0] == "sent"


def test_scrum_575_timestamps_are_compared_in_utc(test_engine, committed) -> None:
    """``created_at`` is naive UTC: a connection in another zone must not
    expire a request hours early."""
    _, _, request_id = committed()
    # One connection throughout: the pool could hand out another one per commit.
    with test_engine.connect() as connection, Session(connection) as job:
        _age(job, request_id, LIMIT - timedelta(minutes=30))
        job.execute(text("SET SESSION TIME ZONE 'Africa/Cairo'"))
        job.commit()
        try:
            assert expire_requests(job, after=LIMIT).expired == 0
        finally:
            job.execute(text("SET SESSION TIME ZONE 'UTC'"))
            job.commit()
    assert _outcome(test_engine, request_id)[0] == "sent"
