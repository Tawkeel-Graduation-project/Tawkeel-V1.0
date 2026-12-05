"""Database tests for lawyer availability and structured preferred times (SCRUM-378).

Real endpoints against PostgreSQL in a rolled-back transaction, with
authentication overridden to pick the acting user. Nothing is committed for real.
"""

import importlib.util
import os
import uuid
from datetime import datetime
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from fastapi.testclient import TestClient
from services.availability.slots import WeeklySlot, check_slots
from services.legal.consent import missing_account_consents
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.db.models import (
    AuditEvent,
    AvailabilityBlock,
    AvailabilitySlot,
    LawyerProfile,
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

from test_request_send_integration import VALUES, _intake, _lawyer, _user  # noqa: E402

MIGRATION = "a7d2e4c91b38"
SLOTS = [
    {"weekday": 0, "start": "09:00", "end": "12:00"},
    {"weekday": 0, "start": "13:00", "end": "17:30"},
    {"weekday": 3, "start": "10:15", "end": "14:45"},
]
TIMES = [
    {"weekday": 5, "start": "18:00", "end": "20:00"},
    {"weekday": 1, "start": "17:00", "end": "19:00"},
]
TIMES_SORTED = sorted(TIMES, key=lambda s: (s["weekday"], s["start"]))


@pytest.fixture(scope="module")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    if "availability_slots" not in inspect(engine).get_table_names():
        pytest.fail("Table 'availability_slots' missing; run alembic upgrade head")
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
    """Yields (client, act_as); ``act_as(None)`` calls the API anonymously."""
    acting: dict[str, User | None] = {"user": None}

    def current_user():
        if acting["user"] is None:
            raise HTTPException(status_code=401)
        return acting["user"]

    def session():
        try:
            yield db
        except Exception:
            db.rollback()
            raise

    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_db] = session
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, lambda user: acting.__setitem__("user", user)
    finally:
        app.dependency_overrides.clear()


def _lawyer_user(db: Session, verified: bool = True) -> tuple[User, LawyerProfile]:
    profile = _lawyer(db, verified=verified)
    return db.get(User, profile.user_id), profile


def _stored_slots(db: Session, profile: LawyerProfile) -> list[tuple]:
    db.expire_all()
    rows = db.scalars(
        select(AvailabilitySlot)
        .where(AvailabilitySlot.lawyer_id == profile.id)
        .order_by(AvailabilitySlot.weekday, AvailabilitySlot.start_time)
    )
    return [
        (r.weekday, r.start_time.strftime("%H:%M"), r.end_time.strftime("%H:%M"))
        for r in rows
    ]


def _events(db: Session, actor: User, action: str) -> list[AuditEvent]:
    return list(
        db.scalars(
            select(AuditEvent)
            .where(AuditEvent.actor_id == actor.id, AuditEvent.action == action)
            .order_by(AuditEvent.created_at, AuditEvent.id)
        )
    )


# --- weekly slots -----


def test_put_replaces_the_whole_set_and_get_returns_it(api, db) -> None:
    client, act_as = api
    user, profile = _lawyer_user(db)
    act_as(user)

    first = client.put("/lawyer/availability/slots", json={"slots": SLOTS})
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["timezone"] == "Africa/Cairo"
    assert [
        {k: s[k] for k in ("weekday", "start", "end")} for s in body["slots"]
    ] == SLOTS
    assert all(uuid.UUID(s["id"]) for s in body["slots"])
    assert client.get("/lawyer/availability").json() == body

    second = client.put("/lawyer/availability/slots", json={"slots": SLOTS[2:]})
    assert second.status_code == 200
    assert _stored_slots(db, profile) == [(3, "10:15", "14:45")]

    assert (
        client.put("/lawyer/availability/slots", json={"slots": []}).status_code == 200
    )
    assert _stored_slots(db, profile) == []

    events = _events(db, user, "availability.updated")
    # One transaction: same created_at, so compare without order.
    assert sorted(e.after["slot_count"] for e in events) == [0, 1, 3]
    assert all(set(e.after) == {"slot_count"} for e in events)
    assert all(e.before is None for e in events)


@pytest.mark.parametrize(
    "bad",
    [
        [*SLOTS, {"weekday": 0, "start": "11:00", "end": "13:30"}],  # overlap
        [*SLOTS, {"weekday": 4, "start": "10:00", "end": "09:00"}],  # start > end
        [*SLOTS, {"weekday": 4, "start": "10:07", "end": "11:00"}],  # granularity
        [*SLOTS, {"weekday": 8, "start": "10:00", "end": "11:00"}],  # weekday
    ],
)
def test_an_invalid_set_leaves_the_old_one_untouched(api, db, bad) -> None:
    client, act_as = api
    user, profile = _lawyer_user(db)
    act_as(user)
    client.put("/lawyer/availability/slots", json={"slots": SLOTS})
    before = _stored_slots(db, profile)

    resp = client.put("/lawyer/availability/slots", json={"slots": bad})

    assert resp.status_code == 422
    assert _stored_slots(db, profile) == before
    assert len(_events(db, user, "availability.updated")) == 1


def test_lawyers_only_see_and_change_their_own_slots(api, db) -> None:
    client, act_as = api
    alice, alice_profile = _lawyer_user(db)
    bob, bob_profile = _lawyer_user(db)
    act_as(alice)
    client.put("/lawyer/availability/slots", json={"slots": SLOTS})
    act_as(bob)
    assert client.get("/lawyer/availability").json()["slots"] == []
    client.put("/lawyer/availability/slots", json={"slots": SLOTS[:1]})
    assert len(_stored_slots(db, alice_profile)) == 3
    assert len(_stored_slots(db, bob_profile)) == 1


def test_client_cannot_manage_availability(api, db) -> None:
    client, act_as = api
    act_as(_user(db))
    assert client.get("/lawyer/availability").status_code == 403
    assert (
        client.put("/lawyer/availability/slots", json={"slots": SLOTS}).status_code
        == 403
    )


def test_lawyer_without_consent_is_blocked(api, db, monkeypatch) -> None:
    monkeypatch.setattr(
        "app.legal.dependencies.missing_account_consents", missing_account_consents
    )
    client, act_as = api
    user, _ = _lawyer_user(db)
    act_as(user)
    resp = client.get("/lawyer/availability")
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "consent_required"


# --- blocks -----


def _block_body(**extra):
    return {
        "start_at": "2027-01-10T09:00:00+02:00",
        "end_at": "2027-01-10T17:00:00+02:00",
        **extra,
    }


def test_blocks_are_created_listed_in_utc_and_deleted(api, db) -> None:
    client, act_as = api
    user, profile = _lawyer_user(db)
    act_as(user)

    created = client.post(
        "/lawyer/availability/blocks", json=_block_body(reason="محكمة")
    )
    assert created.status_code == 201, created.text
    block = created.json()
    assert block == {
        "id": block["id"],
        "start_at": "2027-01-10T07:00:00Z",
        "end_at": "2027-01-10T15:00:00Z",
        "reason": "محكمة",
    }
    row = db.get(AvailabilityBlock, uuid.UUID(block["id"]))
    assert (row.starts_at, row.ends_at) == (
        datetime(2027, 1, 10, 7, 0),
        datetime(2027, 1, 10, 15, 0),
    )
    assert client.get("/lawyer/availability").json()["blocks"] == [block]

    assert (
        client.delete(f"/lawyer/availability/blocks/{block['id']}").status_code == 204
    )
    assert client.get("/lawyer/availability").json()["blocks"] == []
    assert (
        client.delete(f"/lawyer/availability/blocks/{block['id']}").status_code == 404
    )

    events = _events(db, user, "availability.updated")
    assert sorted(e.after["block_count"] for e in events) == [0, 1]
    assert all(set(e.after) == {"block_count"} for e in events)


def test_cannot_delete_another_lawyers_block(api, db) -> None:
    client, act_as = api
    alice, _ = _lawyer_user(db)
    bob, _ = _lawyer_user(db)
    act_as(alice)
    block_id = client.post("/lawyer/availability/blocks", json=_block_body()).json()[
        "id"
    ]

    act_as(bob)
    assert client.delete(f"/lawyer/availability/blocks/{block_id}").status_code == 403
    assert (
        client.delete(f"/lawyer/availability/blocks/{uuid.uuid4()}").status_code == 404
    )
    assert db.get(AvailabilityBlock, uuid.UUID(block_id)) is not None


def test_client_cannot_add_or_delete_blocks(api, db) -> None:
    client, act_as = api
    act_as(_user(db))
    assert (
        client.post("/lawyer/availability/blocks", json=_block_body()).status_code
        == 403
    )
    assert (
        client.delete(f"/lawyer/availability/blocks/{uuid.uuid4()}").status_code == 403
    )


# --- GET /client/lawyers -----


def test_client_lawyers_show_weekly_slots_but_no_blocks(api, db) -> None:
    client, act_as = api
    user, profile = _lawyer_user(db)
    hidden_user, hidden = _lawyer_user(db, verified=False)
    for lawyer in (user, hidden_user):
        act_as(lawyer)
        client.put("/lawyer/availability/slots", json={"slots": SLOTS})
        client.post("/lawyer/availability/blocks", json=_block_body(reason="إجازة"))
    no_slots_user, no_slots = _lawyer_user(db)

    act_as(_user(db))
    resp = client.get("/client/lawyers")

    assert resp.status_code == 200
    listed = {entry["id"]: entry for entry in resp.json()}
    assert str(hidden.id) not in listed
    assert listed[str(profile.id)]["availability"] == SLOTS
    assert listed[str(no_slots.id)]["availability"] == []
    text_ = resp.text
    assert "إجازة" not in text_ and "block" not in text_ and "reason" not in text_


# --- structured preferred times: PATCH -> approve -> snapshot -> lawyer -----


def _patch(client, wf, **body):
    return client.patch(f"/client/intakes/{wf.id}/summary", json=body)


def _approve(client, wf, **extra):
    return client.post(
        f"/client/intakes/{wf.id}/approve",
        json={"confirmed": True, "fields": VALUES, **extra},
    )


def test_preferred_times_flow_from_patch_to_the_lawyer(api, db) -> None:
    client, act_as = api
    owner = _user(db)
    wf = _intake(db, owner, approve=False)
    lawyer_user, lawyer = _lawyer_user(db)
    act_as(owner)

    patched = _patch(client, wf, preferred_times_structured=TIMES)
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["preferred_times_structured"] == TIMES_SORTED
    # The free-text field is untouched.
    assert body["fields"]["preferred_times"]["value"] == VALUES["preferred_times"]
    (event,) = [
        e for e in _events(db, owner, "summary.edited") if e.workflow_id == wf.id
    ]
    assert event.after == {"changed_fields": ["preferred_times_structured"]}

    # Approve compares like fields: what the client saw must match (any order).
    assert _approve(client, wf).status_code == 409
    assert _approve(client, wf, preferred_times_structured=TIMES[:1]).status_code == 409
    approved = _approve(client, wf, preferred_times_structured=TIMES)
    assert approved.status_code == 200, approved.text
    assert approved.json()["preferred_times_structured"] == TIMES_SORTED

    db.expire_all()
    snapshot = db.get(Workflow, wf.id).state["summary"]
    assert snapshot["preferred_times_structured"] == TIMES_SORTED
    assert snapshot["fields"]["preferred_times"]["value"] == VALUES["preferred_times"]

    # Frozen after approval.
    assert _patch(client, wf, preferred_times_structured=[]).status_code == 409

    sent = client.post(
        f"/client/intakes/{wf.id}/send", json={"lawyer_id": str(lawyer.id)}
    )
    assert sent.status_code == 201, sent.text
    act_as(lawyer_user)
    (request,) = client.get("/lawyer/requests").json()
    assert request["summary"]["preferred_times_structured"] == TIMES_SORTED


def test_approve_without_structured_times_still_works(api, db) -> None:
    """Manal's screens never send the new key."""
    client, act_as = api
    owner = _user(db)
    wf = _intake(db, owner, approve=False)
    act_as(owner)

    resp = _approve(client, wf)

    assert resp.status_code == 200, resp.text
    assert resp.json()["preferred_times_structured"] == []
    db.expire_all()
    assert db.get(Workflow, wf.id).state["summary"]["preferred_times_structured"] == []


def test_approve_with_extra_structured_times_is_409(api, db) -> None:
    client, act_as = api
    owner = _user(db)
    wf = _intake(db, owner, approve=False)
    act_as(owner)
    assert _approve(client, wf, preferred_times_structured=TIMES).status_code == 409


@pytest.mark.parametrize("clear", [None, []])
def test_patch_null_or_empty_clears_and_omitted_keeps(api, db, clear) -> None:
    client, act_as = api
    owner = _user(db)
    wf = _intake(db, owner, approve=False)
    act_as(owner)
    _patch(client, wf, preferred_times_structured=TIMES)

    kept = _patch(client, wf, fields={"city": "القاهرة"})
    assert kept.json()["preferred_times_structured"] == TIMES_SORTED

    cleared = _patch(client, wf, preferred_times_structured=clear)
    assert cleared.status_code == 200
    assert cleared.json()["preferred_times_structured"] == []


@pytest.mark.parametrize(
    "bad",
    [
        [
            {"weekday": 1, "start": "17:00", "end": "19:00"},
            {"weekday": 1, "start": "18:00", "end": "20:00"},
        ],
        [{"weekday": 1, "start": "19:00", "end": "17:00"}],
        [{"weekday": 1, "start": "17:10", "end": "19:00"}],
    ],
)
def test_invalid_structured_times_are_422_and_nothing_is_saved(api, db, bad) -> None:
    client, act_as = api
    owner = _user(db)
    wf = _intake(db, owner, approve=False)
    act_as(owner)
    _patch(client, wf, preferred_times_structured=TIMES)

    resp = _patch(
        client, wf, fields={"city": "القاهرة"}, preferred_times_structured=bad
    )

    assert resp.status_code == 422
    db.expire_all()
    intake = db.get(Workflow, wf.id).state["intake"]
    assert intake["preferred_times_structured"] == TIMES_SORTED
    assert intake["fields"]["city"]["value"] == VALUES["city"]


def test_preferred_times_need_the_review_phase(api, db) -> None:
    client, act_as = api
    owner = _user(db)
    wf = _intake(db, owner, approve=False)
    wf.state = {**wf.state, "phase": "INTAKE"}
    db.commit()
    act_as(owner)
    assert _patch(client, wf, preferred_times_structured=TIMES).status_code == 409


def test_other_clients_cannot_set_preferred_times(api, db) -> None:
    client, act_as = api
    owner = _user(db)
    wf = _intake(db, owner, approve=False)
    act_as(_user(db))
    assert _patch(client, wf, preferred_times_structured=TIMES).status_code in (
        403,
        404,
    )


# --- migration and seed -----


def _run_migration(db: Session, step: str) -> None:
    path = next(
        (Path(__file__).parents[1] / "alembic" / "versions").glob(f"{MIGRATION}_*.py")
    )
    spec = importlib.util.spec_from_file_location("availability_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db.flush()
    with Operations.context(MigrationContext.configure(db.connection())):
        getattr(module, step)()


def test_migration_moves_weekdays_and_back(db) -> None:
    """In the rolled-back transaction: downgrade = Sunday-first, upgrade = Monday."""
    _, profile = _lawyer_user(db)
    for weekday in range(7):
        db.add(
            AvailabilitySlot(
                lawyer_id=profile.id,
                weekday=weekday,
                start_time=datetime(2026, 1, 1, 9).time(),
                end_time=datetime(2026, 1, 1, 10).time(),
            )
        )
    db.flush()

    def weekdays() -> list[int]:
        return list(
            db.scalars(
                text(
                    "SELECT weekday FROM availability_slots WHERE lawyer_id = :p "
                    "ORDER BY id"
                ),
                {"p": profile.id},
            )
        )

    monday_first = weekdays()
    _run_migration(db, "downgrade")
    # Monday (0) -> 1, ..., Sunday (6) -> 0.
    assert weekdays() == [(d + 1) % 7 for d in monday_first]
    _run_migration(db, "upgrade")
    assert weekdays() == monday_first


def test_seed_produces_valid_weekly_slots(db) -> None:
    from scripts.seed import USERS, seed

    seed(db)
    for data in USERS:
        if data["role"] != "lawyer":
            continue
        user = db.scalar(select(User).where(User.email == data["email"]))
        profile = db.scalar(
            select(LawyerProfile).where(LawyerProfile.user_id == user.id)
        )
        rows = db.scalars(
            select(AvailabilitySlot).where(AvailabilitySlot.lawyer_id == profile.id)
        ).all()
        assert rows
        check_slots([WeeklySlot(r.weekday, r.start_time, r.end_time) for r in rows])
        assert missing_account_consents(db, user.id) == []
