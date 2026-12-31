"""Lawyer availability and structured preferred times (SCRUM-378), no database.

The DB-backed half (replace-all atomicity, blocks CRUD and ownership,
/client/lawyers, the intake PATCH -> approve -> lawyer flow, migration, seed)
is in test_availability_integration.py.
"""

import uuid
from datetime import UTC, datetime, time, timedelta, timezone
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from services.availability.service import (
    BlockValidationError,
    add_block,
    replace_slots,
)
from services.availability.slots import (
    MAX_SLOTS,
    SlotValidationError,
    WeeklySlot,
    check_slots,
)
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.db.models import LawyerProfile, User
from app.db.session import get_db
from app.main import app


def S(weekday: int, start: str, end: str) -> WeeklySlot:  # noqa: N802
    return WeeklySlot.parse(weekday, start, end)


# --- slot rules -----


def test_valid_slots_come_back_sorted() -> None:
    slots = [S(3, "09:00", "12:00"), S(0, "14:00", "18:00"), S(0, "09:00", "12:00")]
    assert check_slots(slots) == [
        S(0, "09:00", "12:00"),
        S(0, "14:00", "18:00"),
        S(3, "09:00", "12:00"),
    ]


def test_touching_slots_and_same_times_on_other_days_are_fine() -> None:
    check_slots(
        [S(0, "09:00", "12:00"), S(0, "12:00", "13:00"), S(1, "09:00", "12:00")]
    )


def test_empty_set_is_valid() -> None:
    assert check_slots([]) == []


@pytest.mark.parametrize(
    ("slots", "message"),
    [
        ([S(0, "10:00", "10:00")], "before end"),
        ([S(0, "12:00", "10:00")], "before end"),
        ([S(0, "10:05", "11:00")], "15-minute"),
        ([S(0, "10:00", "11:50")], "15-minute"),
        ([WeeklySlot(0, time(10, 0, 30), time(11))], "15-minute"),
        ([S(7, "10:00", "11:00")], "weekday"),
        ([S(-1, "10:00", "11:00")], "weekday"),
        ([S(2, "09:00", "12:00"), S(2, "11:45", "13:00")], "overlap"),
        ([S(2, "09:00", "12:00"), S(2, "10:00", "11:00")], "overlap"),
        ([S(2, "09:00", "12:00"), S(2, "09:00", "12:00")], "overlap"),
        ([WeeklySlot(0, time(10, tzinfo=UTC), time(11, tzinfo=UTC))], "local"),
    ],
)
def test_invalid_slots_are_rejected(slots, message) -> None:
    with pytest.raises(SlotValidationError, match=message):
        check_slots(slots)


def test_at_most_fifty_slots() -> None:
    fifty = [S(d, f"{h:02d}:00", f"{h:02d}:30") for d in range(7) for h in range(8)]
    check_slots(fifty[:MAX_SLOTS])
    with pytest.raises(SlotValidationError, match="At most"):
        check_slots(fifty[: MAX_SLOTS + 1])


def test_replace_slots_validates_before_touching_the_db() -> None:
    db = Mock(spec=Session)
    profile = LawyerProfile(id=uuid.uuid4())
    with pytest.raises(SlotValidationError):
        replace_slots(
            db,
            profile,
            [S(0, "09:00", "12:00"), S(0, "11:00", "13:00")],
            actor_id=uuid.uuid4(),
        )
    db.execute.assert_not_called()
    db.add_all.assert_not_called()


# --- block rules -----

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
CAIRO = timezone(timedelta(hours=2))


def _add(start, end, reason=None):
    db = Mock(spec=Session)
    db.scalars.return_value = []
    db.scalar.return_value = False  # no booked meeting in the way
    return add_block(
        db,
        LawyerProfile(id=uuid.uuid4()),
        start,
        end,
        reason,
        actor_id=uuid.uuid4(),
        now=NOW,
    )


def test_block_is_stored_as_naive_utc() -> None:
    block = _add(
        datetime(2026, 12, 10, 9, 0, tzinfo=CAIRO),
        datetime(2026, 12, 10, 17, 0, tzinfo=CAIRO),
        "  محكمة  ",
    )
    assert block.starts_at == datetime(2026, 12, 10, 7, 0)
    assert block.ends_at == datetime(2026, 12, 10, 15, 0)
    assert block.reason == "محكمة"


@pytest.mark.parametrize(
    ("start", "end", "reason", "message"),
    [
        (NOW + timedelta(days=1), NOW + timedelta(days=1), None, "after"),
        (NOW + timedelta(days=2), NOW + timedelta(days=1), None, "after"),
        (NOW, NOW + timedelta(days=366), None, "one year"),
        (NOW, NOW + timedelta(hours=1), "x" * 201, "200"),
        (NOW.replace(tzinfo=None), NOW + timedelta(hours=1), None, "offset"),
    ],
)
def test_invalid_blocks_are_rejected(start, end, reason, message) -> None:
    with pytest.raises(BlockValidationError, match=message):
        _add(start, end, reason)


def test_block_up_to_one_year_ahead_and_200_char_reason_are_fine() -> None:
    _add(NOW, NOW + timedelta(days=365), "x" * 200)


# --- API: validation and roles (Mock DB) -----


def _user(role: str) -> User:
    return User(
        id=uuid.uuid4(),
        email=f"{role}@example.com",
        role=role,
        password_hash="x",
        created_at=datetime(2026, 12, 1),
    )


@pytest.fixture
def api():
    db = Mock(spec=Session)
    profile = LawyerProfile(id=uuid.uuid4(), user_id=uuid.uuid4())
    db.scalar.return_value = profile
    db.scalars.return_value = []
    acting = {"user": _user("lawyer")}
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: acting["user"]
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, db, acting
    finally:
        app.dependency_overrides.clear()


def _slot(weekday=0, start="10:00", end="12:00", **extra):
    return {"weekday": weekday, "start": start, "end": end, **extra}


@pytest.mark.parametrize(
    "slots",
    [
        [_slot(start="9:00")],
        [_slot(start="24:00")],
        [_slot(end="12:00:00")],
        [_slot(start="10:00+02:00")],
        [_slot(weekday=7)],
        [_slot(weekday=-1)],
        [_slot(note="x")],
        [{"weekday": 0, "start": "10:00"}],
        [_slot(start="12:00", end="10:00")],
        [_slot(start="10:10")],
        [_slot(start="10:00", end="12:00"), _slot(start="11:00", end="13:00")],
        [_slot(d, f"{h:02d}:00", f"{h:02d}:30") for d in range(7) for h in range(8)],
    ],
)
def test_put_invalid_slots_is_422_and_changes_nothing(api, slots) -> None:
    client, db, _ = api
    resp = client.put("/lawyer/availability/slots", json={"slots": slots})
    assert resp.status_code == 422, resp.text
    db.execute.assert_not_called()
    db.commit.assert_not_called()


def test_get_availability_shape(api) -> None:
    client, _, _ = api
    assert client.get("/lawyer/availability").json() == {
        "timezone": "Africa/Cairo",
        "slots": [],
        "blocks": [],
    }


@pytest.mark.parametrize(
    "body",
    [
        {"start_at": "2026-12-10T09:00:00", "end_at": "2026-12-10T10:00:00+02:00"},
        {"start_at": "2026-12-10T09:00:00Z"},
        {
            "start_at": "2026-12-10T09:00:00Z",
            "end_at": "2026-12-10T10:00:00Z",
            "reason": "x" * 201,
        },
        {
            "start_at": "2026-12-10T10:00:00Z",
            "end_at": "2026-12-10T09:00:00Z",
        },
        {
            "start_at": "2026-12-10T09:00:00Z",
            "end_at": "2030-12-10T10:00:00Z",
        },
    ],
)
def test_post_invalid_block_is_422(api, body) -> None:
    client, db, _ = api
    assert client.post("/lawyer/availability/blocks", json=body).status_code == 422
    db.commit.assert_not_called()


def test_delete_block_with_a_bad_id_is_422(api) -> None:
    client, _, _ = api
    assert client.delete("/lawyer/availability/blocks/not-a-uuid").status_code == 422


AVAILABILITY_ROUTES = [
    ("GET", "/lawyer/availability", None),
    ("PUT", "/lawyer/availability/slots", {"slots": []}),
    (
        "POST",
        "/lawyer/availability/blocks",
        {"start_at": "2026-12-10T09:00:00Z", "end_at": "2026-12-10T10:00:00Z"},
    ),
    ("DELETE", f"/lawyer/availability/blocks/{uuid.uuid4()}", None),
]


@pytest.mark.parametrize(("method", "path", "body"), AVAILABILITY_ROUTES)
@pytest.mark.parametrize("role", ["client", "admin"])
def test_only_lawyers_manage_availability(api, method, path, body, role) -> None:
    client, db, acting = api
    acting["user"] = _user(role)
    resp = client.request(method, path, json=body)
    assert resp.status_code == 403
    db.commit.assert_not_called()


@pytest.mark.parametrize(("method", "path", "body"), AVAILABILITY_ROUTES)
def test_availability_needs_login(api, method, path, body) -> None:
    client, _, _ = api
    del app.dependency_overrides[get_current_user]
    assert client.request(method, path, json=body).status_code == 401


@pytest.mark.parametrize(("method", "path", "body"), AVAILABILITY_ROUTES)
def test_availability_needs_consent(api, monkeypatch, method, path, body) -> None:
    client, _, _ = api
    monkeypatch.setattr(
        "app.legal.dependencies.missing_account_consents", lambda *_: ["terms"]
    )
    resp = client.request(method, path, json=body)
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "consent_required"


# --- intake request bodies -----


@pytest.mark.parametrize(
    "slots",
    [[_slot(start="9:00")], [_slot(weekday=9)], [_slot(extra=1)]],
)
@pytest.mark.parametrize("action", ["summary", "approve"])
def test_malformed_preferred_times_are_422(api, slots, action) -> None:
    client, _, acting = api
    acting["user"] = _user("client")
    intake = uuid.uuid4()
    if action == "summary":
        resp = client.patch(
            f"/client/intakes/{intake}/summary",
            json={"preferred_times_structured": slots},
        )
    else:
        resp = client.post(
            f"/client/intakes/{intake}/approve",
            json={"confirmed": True, "fields": {}, "preferred_times_structured": slots},
        )
    assert resp.status_code == 422
