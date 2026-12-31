"""Only verified lawyers reach clients, and the badge is current (SCRUM-550).

One test per path a client reaches a lawyer through: the list, matching (and
its explanation), sending, re-sending after a decline; the ``verified`` /
``lawyer_verified`` fields on requests, intakes and cases; the auto-decline
on unverify; and the accept guard. Runs in a rolled-back transaction.
"""

import importlib.util
import os
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from services.lawyers.profile import set_verified
from services.requests.send import LawyerUnavailableError, send_request
from services.requests.service import accept_request
from services.security.deletion import (
    OPEN_CASES,
    DeletionRefusedError,
    delete_user_personal_data,
)
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.db.models import AuditEvent, Case, LawyerProfile, Request, User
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

from test_request_send_integration import (  # noqa: E402
    _cleanup,
    _intake,
    _lawyer,
    _send,
    _user,
)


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

    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, act_as
    finally:
        app.dependency_overrides.clear()


def _owner(db, api):
    client, act_as = api
    owner = _user(db)
    act_as(owner)
    return client, act_as, owner


def _lawyer_user(db, profile: LawyerProfile) -> User:
    return db.get(User, profile.user_id)


def _unverify(api, db, profile: LawyerProfile) -> User:
    client, act_as = api
    admin = _user(db, role="admin")
    act_as(admin)
    resp = client.post(f"/admin/lawyers/{profile.id}/unverify")
    assert resp.status_code == 200
    assert resp.json()["verified"] is False
    return admin


def _deleted(db, profile: LawyerProfile) -> None:
    delete_user_personal_data(db, user_id=profile.user_id)
    db.commit()


# --- paths: list, matching, send, re-send -------------------------------------------


def test_list_and_matching_show_only_verified_lawyers_with_the_badge(api, db) -> None:
    shown = _lawyer(db, name="أ. سارة")
    unverified = _lawyer(db, verified=False, name="أ. عمر")
    gone = _lawyer(db, name="أ. محذوف")
    _deleted(db, gone)
    client, _, owner = _owner(db, api)
    wf = _intake(db, owner)

    listed = client.get("/client/lawyers").json()
    matched = client.get(f"/client/intakes/{wf.id}/lawyers").json()["lawyers"]
    for items in (listed, matched):
        ids = {i["id"] for i in items}
        assert str(shown.id) in ids
        assert not {str(unverified.id), str(gone.id)} & ids
        assert all(i["verified"] is True for i in items)
    # The "why suggested" line is only ever built for a listed lawyer.
    assert all(i["explanation"] for i in matched)


def test_send_checks_the_lawyer_itself(api, db) -> None:
    client, _, owner = _owner(db, api)
    unverified = _lawyer(db, verified=False)
    anonymized = _lawyer(db)
    _deleted(db, anonymized)
    # Deleted but still flagged verified (not possible through the app; the
    # send must not rely on deletion clearing the flag).
    tombstone = _lawyer(db)
    _lawyer_user(db, tombstone).deleted_at = _lawyer_user(db, anonymized).deleted_at
    db.commit()
    for lawyer in (unverified, anonymized, tombstone):
        resp = _send(client, _intake(db, owner), lawyer)
        assert resp.status_code == 404, lawyer.id
    unknown = LawyerProfile(id=uuid.uuid4())
    assert _send(client, _intake(db, owner), unknown).status_code == 404
    assert db.scalars(select(Request).where(Request.client_id == owner.id)).all() == []


def test_after_an_unverify_the_client_can_send_elsewhere(api, db) -> None:
    lawyer, other = _lawyer(db), _lawyer(db, name="أ. آخر")
    client, act_as, owner = _owner(db, api)
    wf = _intake(db, owner)
    assert _send(client, wf, lawyer).status_code == 201

    _unverify(api, db, lawyer)

    act_as(owner)
    matched = client.get(f"/client/intakes/{wf.id}/lawyers").json()["lawyers"]
    assert str(lawyer.id) not in {i["id"] for i in matched}
    assert _send(client, wf, lawyer).status_code == 404
    resent = _send(client, wf, other)
    assert resent.status_code == 201
    intake = client.get(f"/client/intakes/{wf.id}").json()
    # One transaction in this test: both rows share created_at, so look them
    # up by lawyer rather than by position.
    by_lawyer = {
        r["lawyer_id"]: r for r in [intake["request"], *intake["previous_requests"]]
    }
    assert (
        by_lawyer[str(other.id)]["status"],
        by_lawyer[str(other.id)]["lawyer_verified"],
    ) == ("sent", True)
    old = by_lawyer[str(lawyer.id)]
    assert (old["status"], old["lawyer_verified"]) == ("declined", False)


# --- the auto-decline ---------------------------------------------------------------


def test_unverify_declines_only_sent_requests(api, db) -> None:
    lawyer = _lawyer(db)
    client, act_as, owner = _owner(db, api)
    sent_id = _send(client, _intake(db, owner), lawyer).json()["id"]
    accepted_id = _send(client, _intake(db, owner), lawyer).json()["id"]
    act_as(_lawyer_user(db, lawyer))
    assert client.post(f"/lawyer/requests/{accepted_id}/accept").status_code == 200

    admin = _unverify(api, db, lawyer)

    db.expire_all()
    assert db.get(Request, uuid.UUID(sent_id)).status == "declined"
    assert db.get(Request, uuid.UUID(sent_id)).responded_at is not None
    assert db.get(Request, uuid.UUID(sent_id)).declined_by_system is True
    assert db.get(Request, uuid.UUID(accepted_id)).declined_by_system is False
    assert db.get(Request, uuid.UUID(accepted_id)).status == "accepted"
    case = db.scalar(select(Case).where(Case.request_id == uuid.UUID(accepted_id)))
    assert case.status == "open"
    [event] = db.scalars(
        select(AuditEvent).where(
            AuditEvent.request_id == uuid.UUID(sent_id),
            AuditEvent.action == "request.declined",
        )
    ).all()
    assert event.actor_id == admin.id
    assert event.before == {"status": "sent"}
    assert event.after == {"status": "declined", "reason_given": False, "system": True}
    # Unverifying again changes nothing: still one decline, no new events.
    act_as(admin)
    assert client.post(f"/admin/lawyers/{lawyer.id}/unverify").status_code == 200
    db.expire_all()
    declines = db.scalars(
        select(AuditEvent).where(
            AuditEvent.request_id.in_([uuid.UUID(sent_id), uuid.UUID(accepted_id)]),
            AuditEvent.action == "request.declined",
        )
    ).all()
    assert [e.id for e in declines] == [event.id]


def test_an_unverified_lawyer_cannot_accept_but_can_decline(api, db) -> None:
    lawyer = _lawyer(db)
    client, act_as, owner = _owner(db, api)
    first = _send(client, _intake(db, owner), lawyer).json()["id"]
    second = _send(client, _intake(db, owner), lawyer).json()["id"]
    # Unverified some other way than /unverify (e.g. by hand): requests are
    # still sent, and the accept guard is what stops them.
    lawyer.verified, lawyer.verification_status = False, "not_submitted"
    db.commit()

    act_as(_lawyer_user(db, lawyer))
    assert client.get("/lawyer/requests").status_code == 200  # history stays
    refused = client.post(f"/lawyer/requests/{first}/accept")
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "lawyer_not_verified"
    assert client.post(f"/lawyer/requests/{second}/decline").status_code == 200
    db.expire_all()
    assert db.get(Request, uuid.UUID(first)).status == "sent"
    assert db.scalar(select(Case).where(Case.request_id == uuid.UUID(first))) is None


# --- the badge on requests, intakes and cases ---------------------------------------


def test_the_badge_is_the_current_status(api, db) -> None:
    lawyer = _lawyer(db, name="أ. منى")
    client, act_as, owner = _owner(db, api)
    wf = _intake(db, owner)
    request_id = _send(client, wf, lawyer).json()["id"]
    act_as(_lawyer_user(db, lawyer))
    case_id = client.post(f"/lawyer/requests/{request_id}/accept").json()["case_id"]
    assert client.get("/lawyer/profile").json()["verified"] is True

    def views():
        act_as(owner)
        request = client.get(f"/client/requests/{request_id}").json()
        listed = client.get("/client/requests").json()[0]
        intake = client.get(f"/client/intakes/{wf.id}").json()["request"]
        case = client.get(f"/client/cases/{case_id}").json()
        cases = client.get("/client/cases").json()[0]
        return [request, listed, intake, case, cases]

    for item in views():
        assert (item["lawyer_name"], item["lawyer_verified"]) == ("أ. منى", True)
    assert views()[3]["lawyer_id"] == str(lawyer.id)

    _unverify(api, db, lawyer)

    for item in views():
        assert (item["lawyer_name"], item["lawyer_verified"]) == ("أ. منى", False)
    act_as(_lawyer_user(db, lawyer))
    assert client.get("/lawyer/profile").json()["verified"] is False


def test_a_deleted_lawyer_has_no_name_and_no_badge(api, db) -> None:
    lawyer = _lawyer(db, name="أ. منى")
    client, act_as, owner = _owner(db, api)
    wf = _intake(db, owner)
    request_id = _send(client, wf, lawyer).json()["id"]
    _deleted(db, lawyer)  # declines the sent request too

    act_as(owner)
    for item in (
        client.get(f"/client/requests/{request_id}").json(),
        client.get(f"/client/intakes/{wf.id}").json()["request"],
    ):
        assert item["status"] == "declined"
        assert (item["lawyer_name"], item["lawyer_verified"]) == (None, False)


# --- system declines do not count as the lawyer's (SCRUM-550 fix-up) -------


def test_after_a_system_decline_and_reverify_the_same_lawyer_can_get_it(
    api, db
) -> None:
    lawyer = _lawyer(db)
    client, act_as, owner = _owner(db, api)
    wf = _intake(db, owner)
    first = _send(client, wf, lawyer).json()["id"]
    admin = _unverify(api, db, lawyer)

    act_as(owner)
    old = client.get(f"/client/requests/{first}").json()
    assert (old["status"], old["declined_by_system"]) == ("declined", True)
    assert client.get(f"/client/intakes/{wf.id}").json()["request"][
        "declined_by_system"
    ]

    act_as(admin)
    assert client.post(f"/admin/lawyers/{lawyer.id}/verify").status_code == 200
    act_as(owner)
    matched = client.get(f"/client/intakes/{wf.id}/lawyers").json()["lawyers"]
    assert str(lawyer.id) in {i["id"] for i in matched}
    again = _send(client, wf, lawyer)
    assert again.status_code == 201
    # The active-request rule still applies.
    assert _send(client, wf, _lawyer(db)).status_code == 409


def test_scrum_550_the_lawyer_is_told_who_declined_and_nothing_more(api, db) -> None:
    lawyer = _lawyer(db)
    client, act_as, owner = _owner(db, api)
    by_lawyer = _send(client, _intake(db, owner), lawyer).json()["id"]
    act_as(_lawyer_user(db, lawyer))
    declined = client.post(
        f"/lawyer/requests/{by_lawyer}/decline", json={"reason": "خارج تخصصي"}
    ).json()
    assert (declined["status"], declined["declined_by_system"]) == ("declined", False)

    act_as(owner)
    by_system = _send(client, _intake(db, owner), lawyer).json()["id"]
    _unverify(api, db, lawyer)

    act_as(_lawyer_user(db, lawyer))
    item = client.get(f"/lawyer/requests/{by_system}").json()
    assert (item["status"], item["declined_by_system"]) == ("declined", True)
    assert item["decline_reason"] is None
    assert item["summary"] is None
    listed = client.get("/lawyer/requests").json()
    assert {r["id"]: r["declined_by_system"] for r in listed} == {
        by_lawyer: False,
        by_system: True,
    }
    declined = client.get("/lawyer/requests?status=declined").json()
    assert [r["id"] for r in declined] == [by_lawyer]


def test_after_a_real_decline_the_same_lawyer_is_still_409(api, db) -> None:
    lawyer = _lawyer(db)
    client, act_as, owner = _owner(db, api)
    wf = _intake(db, owner)
    request_id = _send(client, wf, lawyer).json()["id"]
    act_as(_lawyer_user(db, lawyer))
    assert client.post(f"/lawyer/requests/{request_id}/decline").status_code == 200

    act_as(owner)
    assert (
        client.get(f"/client/requests/{request_id}").json()["declined_by_system"]
        is False
    )
    assert _send(client, wf, lawyer).status_code == 409
    matched = client.get(f"/client/intakes/{wf.id}/lawyers").json()["lawyers"]
    assert str(lawyer.id) not in {i["id"] for i in matched}


def test_a_send_racing_an_unverify_is_refused(test_engine) -> None:
    """SCRUM-550 review: the send reads the lawyer FOR SHARE, so it waits for an
    unverify in progress and then refuses, instead of leaving a ``sent``
    request the unverify never saw."""
    with Session(test_engine, expire_on_commit=False) as setup:
        owner, admin = _user(setup), _user(setup, role="admin")
        wf, profile = _intake(setup, owner), _lawyer(setup)
    result: dict[str, str] = {}

    def send() -> None:
        with Session(test_engine) as session:
            try:
                send_request(session, wf.id, profile.id, actor_id=owner.id)
                session.commit()
                result["send"] = "sent"
            except LawyerUnavailableError:
                session.rollback()
                result["send"] = "refused"

    try:
        with Session(test_engine) as unverify:
            set_verified(unverify, profile.id, False, actor_id=admin.id)
            worker = threading.Thread(target=send)
            worker.start()
            time.sleep(0.3)  # the send is now at the lawyer row, waiting
            unverify.commit()
        worker.join(timeout=30)
        assert result == {"send": "refused"}
        with Session(test_engine) as check:
            assert (
                check.scalars(select(Request).where(Request.intake_id == wf.id)).all()
                == []
            )
    finally:
        _cleanup(test_engine, {owner.id, admin.id, profile.user_id}, {wf.id})


def test_a_send_racing_a_lawyers_deletion_is_declined(test_engine) -> None:
    """SCRUM-550 review: deletion locks the profile before the requests, so a
    send in progress finishes first and its request is declined with the
    others, instead of staying ``sent`` to a deleted lawyer."""
    with Session(test_engine, expire_on_commit=False) as setup:
        owner = _user(setup)
        wf, profile = _intake(setup, owner), _lawyer(setup)
    result: dict[str, int] = {}

    def delete() -> None:
        with Session(test_engine) as session:
            done = delete_user_personal_data(session, user_id=profile.user_id)
            session.commit()
            result["declined"] = done.counts["requests_declined"]

    try:
        with Session(test_engine) as sender:
            send_request(sender, wf.id, profile.id, actor_id=owner.id)
            worker = threading.Thread(target=delete)
            worker.start()
            time.sleep(0.3)  # the deletion now waits for the lawyer row
            sender.commit()
        worker.join(timeout=30)
        assert result == {"declined": 1}
        with Session(test_engine) as check:
            request = check.scalars(
                select(Request).where(Request.intake_id == wf.id)
            ).one()
            assert (request.status, request.declined_by_system) == ("declined", True)
    finally:
        _cleanup(test_engine, {owner.id, profile.user_id}, {wf.id})


def test_the_migration_declines_requests_left_with_unavailable_lawyers(
    test_engine,
) -> None:
    """SCRUM-550 review: requests sent before this change to a lawyer who was
    unverified (or deleted) since are declined by the system, and audited."""
    path = next(
        (Path(__file__).parents[1] / "alembic" / "versions").glob("a3f6d8e1c742_*.py")
    )
    spec = importlib.util.spec_from_file_location("declined_by_system", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with Session(test_engine, expire_on_commit=False) as setup:
        owner = _user(setup)
        flows = [_intake(setup, owner) for _ in range(3)]
        lawyers = [_lawyer(setup) for _ in range(3)]
        for wf, lawyer in zip(flows, lawyers):
            send_request(setup, wf.id, lawyer.id, actor_id=owner.id)
        setup.commit()
        # As an unverify or a deletion left them before this change.
        unverified, deleted, kept = lawyers
        setup.get(LawyerProfile, unverified.id).verified = False
        setup.get(LawyerProfile, unverified.id).verification_status = "not_submitted"
        setup.get(User, deleted.user_id).deleted_at = datetime.now(UTC)
        setup.commit()
    try:
        with Session(test_engine) as session:
            session.execute(migration.BACKFILL)
            session.commit()
        with Session(test_engine) as check:
            by_lawyer = {
                r.lawyer_id: r
                for r in check.scalars(
                    select(Request).where(Request.client_id == owner.id)
                )
            }
            assert [
                (by_lawyer[lw.id].status, by_lawyer[lw.id].declined_by_system)
                for lw in lawyers
            ] == [("declined", True), ("declined", True), ("sent", False)]
            events = check.scalars(
                select(AuditEvent).where(
                    AuditEvent.action == "request.declined",
                    AuditEvent.request_id.in_([r.id for r in by_lawyer.values()]),
                )
            ).all()
            assert sorted(str(e.request_id) for e in events) == sorted(
                str(by_lawyer[lw.id].id) for lw in (unverified, deleted)
            )
            assert {(str(e.actor_id), e.after["system"]) for e in events} == {
                (str(uuid.UUID(int=0)), True)
            }
    finally:
        _cleanup(
            test_engine,
            {owner.id, *(lw.user_id for lw in lawyers)},
            {wf.id for wf in flows},
        )


def test_an_accept_racing_a_lawyers_deletion_never_deadlocks(test_engine) -> None:
    """SCRUM-550 review: deletion locks the profile before the user, the order
    accept uses (profile FOR SHARE, then its audit row's key share on the
    user). The accept finishes, and its case then refuses the deletion."""
    with Session(test_engine, expire_on_commit=False) as setup:
        owner = _user(setup)
        wf, profile = _intake(setup, owner), _lawyer(setup)
        request = send_request(setup, wf.id, profile.id, actor_id=owner.id)
        setup.commit()
    result: dict[str, str] = {}

    def delete() -> None:
        with Session(test_engine) as session:
            try:
                delete_user_personal_data(session, user_id=profile.user_id)
                session.commit()
                result["delete"] = "deleted"
            except DeletionRefusedError as exc:
                session.rollback()
                result["delete"] = exc.code
            except Exception as exc:  # a deadlock shows up here
                result["delete"] = type(exc).__name__

    try:
        with Session(test_engine) as accept:
            # The start of accept_request: the lawyer row FOR SHARE.
            accept.execute(
                select(LawyerProfile)
                .where(LawyerProfile.id == profile.id)
                .with_for_update(read=True)
            )
            worker = threading.Thread(target=delete)
            worker.start()
            time.sleep(0.3)  # the deletion now waits for the lawyer row
            accept_request(
                accept, accept.get(Request, request.id), actor_id=profile.user_id
            )
            accept.commit()
        worker.join(timeout=30)
        assert result == {"delete": OPEN_CASES}
    finally:
        _cleanup(test_engine, {owner.id, profile.user_id}, {wf.id})
