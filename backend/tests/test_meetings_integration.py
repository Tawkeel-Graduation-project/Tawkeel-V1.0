"""Booking a meeting (SCRUM-381, SCRUM-267): the real endpoints against
PostgreSQL in a rolled-back transaction, with a fixed clock."""

import uuid
from datetime import UTC, datetime, time, timedelta

import pytest
from fastapi.testclient import TestClient
from services.security.deletion import delete_user_personal_data
from sqlalchemy import select, update
from test_request_send_integration import (  # skips without a database
    _lawyer,
    _user,
    api,  # noqa: F401 - fixtures
    db,  # noqa: F401, F811
    test_engine,  # noqa: F401
)

from app.core.timestamps import utc_clock
from app.db.models import (
    AuditEvent,
    AvailabilityBlock,
    AvailabilitySlot,
    Case,
    LawyerProfile,
    Meeting,
    Notification,
    Request,
    User,
)
from app.main import app

NOW = datetime(2027, 1, 10, 10, tzinfo=UTC)  # Sunday, 12:00 in Cairo
MONDAY_TEN = datetime(2027, 1, 11, 8, tzinfo=UTC)  # 10:00 in Cairo
HALF_HOUR = timedelta(minutes=30)


def z(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


class World:
    """People, accepted requests and the clock."""

    def __init__(self, http: TestClient, act_as, db) -> None:  # noqa: F811
        self.http, self.act_as, self.db = http, act_as, db
        self.now = NOW
        self.client = _user(db)
        self.lawyer = self.new_lawyer()
        self.request = self.accepted()

    def new_lawyer(self) -> LawyerProfile:
        """Verified, free on Mondays from 10:00 to 13:00."""
        lawyer = _lawyer(self.db)
        self.db.add(
            AvailabilitySlot(
                lawyer_id=lawyer.id, weekday=0, start_time=time(10), end_time=time(13)
            )
        )
        self.db.commit()
        return lawyer

    def accepted(self, client: User | None = None, lawyer=None, case="open") -> Request:
        request = Request(
            client_id=(client or self.client).id,
            lawyer_id=(lawyer or self.lawyer).id,
            status="accepted",
        )
        self.db.add(request)
        self.db.flush()
        if case:
            self.db.add(
                Case(request_id=request.id, lawyer_id=request.lawyer_id, status=case)
            )
        self.db.commit()
        return request

    def book(self, start=MONDAY_TEN, request: Request | None = None, who=None):
        request = request or self.request
        self.act_as(who or self.db.get(User, request.client_id))
        return self.http.post(
            f"/client/requests/{request.id}/meeting",
            json={"starts_at": start if isinstance(start, str) else z(start)},
        )

    def booked(self, *args, **kwargs) -> dict:
        resp = self.book(*args, **kwargs)
        assert resp.status_code == 201, resp.text
        return resp.json()

    def cancel(self, meeting_id, side="client", who: User | None = None):
        lawyer_user = self.db.get(User, self.lawyer.user_id)
        self.act_as(who or (self.client if side == "client" else lawyer_user))
        return self.http.post(f"/{side}/meetings/{meeting_id}/cancel")

    def meetings(self) -> list[Meeting]:
        self.db.expire_all()
        return list(self.db.scalars(select(Meeting).order_by(Meeting.starts_at)))


@pytest.fixture
def world(api, db):  # noqa: F811
    http, act_as = api
    world = World(http, act_as, db)
    app.dependency_overrides[utc_clock] = lambda: world.now
    return world


def refused(resp, code: str) -> dict:
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == code
    assert detail["message_ar"].strip()
    assert detail["retryable"] is False
    return detail


# --- Booking ------------------------------------------------------------------------


def test_scrum_381_a_client_books_a_free_time(world) -> None:
    body = world.booked()

    assert body == {
        "id": body["id"],
        "request_id": str(world.request.id),
        "starts_at": "2027-01-11T08:00:00Z",
        "ends_at": "2027-01-11T08:30:00Z",
        "status": "booked",
    }
    (meeting,) = world.meetings()
    assert (str(meeting.id), meeting.client_id, meeting.lawyer_id) == (
        body["id"],
        world.client.id,
        world.lawyer.id,
    )
    assert meeting.starts_at == datetime(2027, 1, 11, 8)
    assert meeting.created_at == NOW.replace(tzinfo=None)


def test_scrum_381_any_offset_is_the_same_time(world) -> None:
    assert world.booked("2027-01-11T10:00:00+02:00")["starts_at"] == z(MONDAY_TEN)


def test_scrum_381_the_same_booking_again_changes_nothing(world) -> None:
    first = world.booked()

    again = world.book()

    assert (again.status_code, again.json()) == (200, first)
    refused(world.book(MONDAY_TEN + HALF_HOUR), "meeting_exists")
    # Also when it is too late to book that time now.
    world.now = MONDAY_TEN - timedelta(hours=1)
    assert world.book().status_code == 200
    assert len(world.meetings()) == 1


def test_scrum_381_no_second_meeting_after_the_first_took_place(world) -> None:
    world.booked()
    world.now = MONDAY_TEN + timedelta(days=1)
    refused(world.book(MONDAY_TEN + timedelta(days=7)), "meeting_exists")


def test_scrum_381_another_client_can_not_take_the_same_time(world) -> None:
    world.booked()
    other = world.accepted(client=_user(world.db))

    detail = refused(world.book(request=other), "slot_taken")

    # Nothing about who has it.
    assert set(detail) == {"code", "message_ar", "retryable"}
    world.booked(MONDAY_TEN + HALF_HOUR, request=other)


def test_scrum_381_a_client_can_not_be_in_two_meetings_at_once(world) -> None:
    world.booked()
    elsewhere = world.accepted(lawyer=world.new_lawyer())
    refused(world.book(request=elsewhere), "client_busy")
    world.booked(MONDAY_TEN + HALF_HOUR, request=elsewhere)


@pytest.mark.parametrize(
    "start",
    [
        MONDAY_TEN - HALF_HOUR,  # before the lawyer's hours
        MONDAY_TEN + timedelta(hours=3),  # as they end
        MONDAY_TEN + timedelta(days=1),  # a day without hours
        MONDAY_TEN - timedelta(days=7),  # past
        MONDAY_TEN + timedelta(days=14),  # more than 14 days ahead
    ],
)
def test_scrum_381_only_a_time_the_lawyer_offers(world, start) -> None:
    refused(world.book(start), "slot_unavailable")
    assert world.meetings() == []


def test_scrum_381_at_least_four_hours_ahead(world) -> None:
    world.now = MONDAY_TEN - timedelta(hours=4) + timedelta(seconds=1)
    refused(world.book(), "slot_unavailable")
    world.now = MONDAY_TEN - timedelta(hours=4)
    world.booked()


def test_scrum_381_not_during_time_off(world) -> None:
    world.db.add(
        AvailabilityBlock(
            lawyer_id=world.lawyer.id,
            starts_at=datetime(2027, 1, 11, 8, 15),
            ends_at=datetime(2027, 1, 11, 9),
        )
    )
    world.db.commit()
    refused(world.book(), "slot_unavailable")
    world.booked(MONDAY_TEN + 2 * HALF_HOUR)


@pytest.mark.parametrize("status", ["sent", "declined", "expired", "cancelled"])
def test_scrum_381_only_on_an_accepted_request(world, status) -> None:
    request = world.accepted(case=None)
    request.status = status
    world.db.commit()
    refused(world.book(request=request), "request_not_accepted")


def test_scrum_381_not_on_a_closed_case(world) -> None:
    refused(world.book(request=world.accepted(case="closed")), "case_closed")


def test_scrum_381_no_new_meeting_with_a_lawyer_no_longer_verified(world) -> None:
    kept = world.booked()
    world.db.execute(
        update(LawyerProfile)
        .where(LawyerProfile.id == world.lawyer.id)
        .values(verified=False, verification_status="not_submitted")
    )
    world.db.commit()
    other = world.accepted(client=_user(world.db))
    refused(world.book(MONDAY_TEN + HALF_HOUR, request=other), "lawyer_unavailable")
    # The meeting they already had stays.
    assert [str(m.id) for m in world.meetings()] == [kept["id"]]
    assert world.meetings()[0].status == "booked"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"starts_at": None},
        {"starts_at": "tomorrow"},
        {"starts_at": "2027-01-11T08:00:00"},  # no offset
        {"starts_at": "2027-01-11T08:15:00Z"},
        {"starts_at": "2027-01-11T08:00:01Z"},
        {"starts_at": "0001-01-01T00:00:00+14:00"},
        {"starts_at": "9999-12-31T23:30:00Z"},
        {"starts_at": "2027-01-11T08:00:00Z", "ends_at": "2027-01-11T12:00:00Z"},
    ],
)
def test_scrum_381_invalid_bodies(world, body) -> None:
    world.act_as(world.client)
    resp = world.http.post(f"/client/requests/{world.request.id}/meeting", json=body)
    assert resp.status_code == 422, resp.text
    assert world.meetings() == []


def test_scrum_381_only_the_requests_own_client_books(world) -> None:
    assert world.book(who=_user(world.db)).status_code == 403
    assert world.book(who=world.db.get(User, world.lawyer.user_id)).status_code == 403
    world.act_as(world.client)
    unknown = world.http.post(
        f"/client/requests/{uuid.uuid4()}/meeting", json={"starts_at": z(MONDAY_TEN)}
    )
    assert unknown.status_code == 404
    assert world.meetings() == []


# --- Cancelling (SCRUM-506) ---------------------------------------------------------


@pytest.mark.parametrize("side", ["client", "lawyer"])
def test_scrum_506_either_side_cancels_and_the_time_is_free_again(world, side) -> None:
    first = world.booked()

    resp = world.cancel(first["id"], side)

    assert (resp.status_code, resp.json()) == (200, first | {"status": "cancelled"})
    # Another client can take it, or the same one books again.
    other = world.accepted(client=_user(world.db))
    taken = world.booked(request=other)
    refused(world.book(), "slot_taken")
    again = world.booked(MONDAY_TEN + HALF_HOUR)
    assert len({first["id"], taken["id"], again["id"]}) == 3


def test_scrum_506_the_same_client_takes_the_same_time_back(world) -> None:
    first = world.booked()
    world.cancel(first["id"])
    again = world.booked()
    assert again["id"] != first["id"]
    # The request shows the meeting that counts, not the cancelled one.
    shown = world.http.get(f"/client/requests/{world.request.id}").json()["meeting"]
    assert shown == again


def test_scrum_506_a_cancelled_meeting_stays_visible(world) -> None:
    meeting = world.booked()
    cancelled = world.cancel(meeting["id"], "lawyer").json()
    world.act_as(world.client)
    shown = world.http.get(f"/client/requests/{world.request.id}").json()["meeting"]
    assert shown == cancelled


def test_scrum_506_cancelling_twice_changes_nothing(world) -> None:
    meeting = world.booked()
    first = world.cancel(meeting["id"], "client")
    world.now = MONDAY_TEN + timedelta(days=1)  # also after it would have started
    second = world.cancel(meeting["id"], "lawyer")
    assert (second.status_code, second.json()) == (200, first.json())


def test_scrum_506_until_it_starts(world) -> None:
    meeting = world.booked()
    world.now = MONDAY_TEN
    for side in ("client", "lawyer"):
        refused(world.cancel(meeting["id"], side), "meeting_started")
    world.now = MONDAY_TEN - timedelta(seconds=1)
    assert world.cancel(meeting["id"]).status_code == 200


def test_scrum_506_only_the_two_of_them_cancel(world) -> None:
    meeting = world.booked()
    stranger = _user(world.db)
    other_lawyer = world.db.get(User, world.new_lawyer().user_id)
    lawyer_user = world.db.get(User, world.lawyer.user_id)

    assert world.cancel(meeting["id"], "client", stranger).status_code == 403
    assert world.cancel(meeting["id"], "lawyer", other_lawyer).status_code == 403
    # Each side only through its own route.
    assert world.cancel(meeting["id"], "client", lawyer_user).status_code == 403
    assert world.cancel(meeting["id"], "lawyer", world.client).status_code == 403
    for side in ("client", "lawyer"):
        assert world.cancel(uuid.uuid4(), side).status_code == 404
    assert world.meetings()[0].status == "booked"


def test_scrum_506_a_lawyer_no_longer_verified_can_still_cancel(world) -> None:
    meeting = world.booked()
    world.lawyer.verified = False
    world.lawyer.verification_status = "not_submitted"
    world.db.commit()
    assert world.cancel(meeting["id"], "lawyer").status_code == 200


def test_scrum_381_booking_and_cancelling_can_not_be_looped(world) -> None:
    for _ in range(5):
        assert world.cancel(world.booked()["id"]).status_code == 200
    resp = world.book()
    assert resp.status_code == 429
    assert resp.json()["detail"]["code"] == "booking_limit"


# --- What each side sees ----------------------------------------------------------


def test_scrum_381_both_sides_see_the_meeting_on_the_request(world) -> None:
    without = world.accepted()
    lawyer_user = world.db.get(User, world.lawyer.user_id)

    def seen(who: User, side: str) -> dict:
        world.act_as(who)
        listed = world.http.get(f"/{side}/requests").json()
        for item in listed:
            one = world.http.get(f"/{side}/requests/{item['id']}").json()
            assert one["meeting"] == item["meeting"]
        return {item["id"]: item["meeting"] for item in listed}

    assert seen(world.client, "client")[str(world.request.id)] is None

    booked = world.booked()

    expected = {str(world.request.id): booked, str(without.id): None}
    assert seen(world.client, "client") == expected
    assert seen(lawyer_user, "lawyer") == expected


# --- Who is told, and what is recorded --------------------------------------------


def _told(world, user: User) -> list[tuple]:
    """The user's meeting notifications, oldest first: type, text, link."""
    world.act_as(user)
    items = world.http.get("/notifications").json()["items"]
    return [
        (n["type"], n["message"], n["link"])
        for n in reversed(items)
        if n["type"].startswith("meeting_")
    ]


def _recorded(world) -> list[AuditEvent]:
    world.db.expire_all()
    return list(
        world.db.scalars(
            select(AuditEvent)
            .where(AuditEvent.action.like("meeting.%"))
            .where(AuditEvent.request_id == world.request.id)
            .order_by(AuditEvent.created_at, AuditEvent.action)
        )
    )


def test_scrum_381_the_lawyer_is_told_of_a_booking_once(world) -> None:
    lawyer_user = world.db.get(User, world.lawyer.user_id)
    world.booked()
    world.book()  # the same again
    refused(world.book(MONDAY_TEN + HALF_HOUR), "meeting_exists")

    ((kind, text, link),) = _told(world, lawyer_user)
    assert kind == "meeting_booked"
    assert text.endswith("الموعد: الاثنين ١١ يناير ٢٠٢٧، ١٠:٠٠ ص.")
    assert link == f"/lawyer/requests/{world.request.id}"
    assert _told(world, world.client) == []
    assert [e.action for e in _recorded(world)] == ["meeting.booked"]


@pytest.mark.parametrize("side", ["client", "lawyer"])
def test_scrum_506_only_the_other_party_is_told_of_a_cancellation(world, side) -> None:
    lawyer_user = world.db.get(User, world.lawyer.user_id)
    actor, other = (
        (world.client, lawyer_user) if side == "client" else (lawyer_user, world.client)
    )
    meeting = world.booked()
    for _ in range(2):
        assert world.cancel(meeting["id"], side).status_code == 200

    (told,) = [n for n in _told(world, other) if n[0] == "meeting_cancelled"]
    assert told[1].endswith("الموعد: الاثنين ١١ يناير ٢٠٢٧، ١٠:٠٠ ص.")
    assert not [n for n in _told(world, actor) if n[0] == "meeting_cancelled"]
    booked, cancelled = _recorded(world)
    assert (booked.actor_id, cancelled.actor_id) == (world.client.id, actor.id)
    times = {"starts_at": meeting["starts_at"], "ends_at": meeting["ends_at"]}
    assert booked.after == {"meeting_id": meeting["id"], "status": "booked", **times}
    assert cancelled.before == {"status": "booked"}
    assert cancelled.after == {
        "meeting_id": meeting["id"],
        "status": "cancelled",
        **times,
    }


def test_scrum_381_a_notification_holds_ids_and_the_time_only(world) -> None:
    world.cancel(world.booked()["id"])
    rows = world.db.scalars(
        select(Notification).where(Notification.type.like("meeting_%"))
    ).all()
    assert len(rows) == 2
    for row in rows:
        assert row.params == {"starts_at": "2027-01-11T08:00Z"}  # no intake here


def test_scrum_381_both_sides_see_it_in_the_timeline(world) -> None:
    world.cancel(world.booked()["id"], "lawyer")
    for who in (world.client, world.db.get(User, world.lawyer.user_id)):
        world.act_as(who)
        events = world.http.get(f"/audit/timeline?request_id={world.request.id}")
        assert {(e["action"], e["actor"]["role"]) for e in events.json()} == {
            ("meeting.booked", "client"),
            ("meeting.cancelled", "lawyer"),
        }


@pytest.mark.parametrize("failing", ["notify", "log_event"])
def test_scrum_381_all_of_it_or_none_of_it(world, monkeypatch, failing) -> None:
    kept = world.booked(request=world.accepted(client=_user(world.db)))

    def crash(*_args, **_kwargs):
        raise RuntimeError("down")

    with monkeypatch.context() as patched:
        patched.setattr(f"services.meetings.service.{failing}", crash)
        assert world.book(MONDAY_TEN + HALF_HOUR).status_code == 500
        assert world.cancel(kept["id"], "lawyer").status_code == 500

    assert [(str(m.id), m.status) for m in world.meetings()] == [(kept["id"], "booked")]
    assert _recorded(world) == []
    assert _told(world, world.client) == []


# --- Time off and weekly hours -------------------------------------------------------


def _take_off(world, start: datetime, end: datetime):
    world.act_as(world.db.get(User, world.lawyer.user_id))
    return world.http.post(
        "/lawyer/availability/blocks", json={"start_at": z(start), "end_at": z(end)}
    )


def test_scrum_381_no_time_off_over_a_booked_meeting(world) -> None:
    meeting = world.booked()
    start, end = MONDAY_TEN, MONDAY_TEN + HALF_HOUR
    minute = timedelta(minutes=1)

    for off in ((start, end), (start - minute, start + minute), (end - minute, end)):
        refused(_take_off(world, *off), "block_overlaps_meetings")
    assert world.db.scalars(select(AvailabilityBlock)).all() == []

    # Right before and right after are free.
    assert _take_off(world, start - HALF_HOUR, start).status_code == 201
    assert _take_off(world, end, end + HALF_HOUR).status_code == 201
    # So is another lawyer's day, and this one once the meeting is cancelled.
    mine, world.lawyer = world.lawyer, world.new_lawyer()
    assert _take_off(world, start, end).status_code == 201
    world.lawyer = mine
    assert world.cancel(meeting["id"], "lawyer").status_code == 200
    assert _take_off(world, start, end).status_code == 201


def test_scrum_381_a_meeting_that_is_over_does_not_stop_time_off(world) -> None:
    world.booked()
    end_of_day = MONDAY_TEN + timedelta(hours=8)
    world.now = MONDAY_TEN + HALF_HOUR - timedelta(seconds=1)
    refused(_take_off(world, MONDAY_TEN, end_of_day), "block_overlaps_meetings")
    world.now = MONDAY_TEN + HALF_HOUR
    assert _take_off(world, MONDAY_TEN, end_of_day).status_code == 201


def test_scrum_381_new_weekly_hours_leave_booked_meetings_alone(world) -> None:
    meeting = world.booked()
    world.act_as(world.db.get(User, world.lawyer.user_id))
    done = world.http.put("/lawyer/availability/slots", json={"slots": []})
    assert done.status_code == 200
    assert world.meetings()[0].status == "booked"
    # The lawyer is no longer free, so once it is cancelled the time is gone.
    world.cancel(meeting["id"])
    refused(world.book(), "slot_unavailable")


# --- Deleted accounts ----------------------------------------------------------------


def _delete_data(world, user_id) -> dict:
    counts = delete_user_personal_data(world.db, user_id=user_id, now=world.now).counts
    world.db.commit()
    return counts


def test_scrum_381_a_deleted_client_frees_the_time_and_the_lawyer_is_told(
    world,
) -> None:
    lawyer_user = world.db.get(User, world.lawyer.user_id)
    world.booked()
    # Cancelled already: nothing more to say.
    world.cancel(world.booked(MONDAY_TEN + HALF_HOUR, world.accepted())["id"])

    counts = _delete_data(world, world.client.id)

    assert (counts["meetings"], world.meetings()) == (2, [])
    ((kind, text, link),) = _told(world, lawyer_user)
    assert (kind, link) == ("meeting_cancelled", "/lawyer")
    assert text == "تم إلغاء أحد مواعيدك. الموعد: الاثنين ١١ يناير ٢٠٢٧، ١٠:٠٠ ص."
    (row,) = world.db.scalars(
        select(Notification).where(Notification.user_id == lawyer_user.id)
    )
    assert (row.request_id, row.target_id) == (None, None)
    assert row.params == {"starts_at": "2027-01-11T08:00Z"}
    world.booked(request=world.accepted(client=_user(world.db)))


@pytest.mark.parametrize("over", [False, True])
def test_scrum_381_no_news_of_a_meeting_that_is_over(world, over) -> None:
    lawyer_user = world.db.get(User, world.lawyer.user_id)
    world.booked()
    world.now = MONDAY_TEN + HALF_HOUR - timedelta(seconds=0 if over else 1)
    _delete_data(world, world.client.id)
    assert len(_told(world, lawyer_user)) == (0 if over else 1)


def test_scrum_381_a_deleted_lawyer_cancels_what_has_not_started(world) -> None:
    """Only possible without an open case, so the cases were closed after."""
    started = world.booked()
    other = _user(world.db)
    coming = world.booked(MONDAY_TEN + HALF_HOUR, world.accepted(client=other))
    world.db.execute(update(Case).values(status="closed"))
    world.db.commit()
    world.now = MONDAY_TEN

    counts = _delete_data(world, world.lawyer.user_id)

    assert counts["meetings_cancelled"] == 1
    assert {str(m.id): m.status for m in world.meetings()} == {
        started["id"]: "booked",
        coming["id"]: "cancelled",
    }
    assert _told(world, world.client) == []
    ((kind, text, _link),) = _told(world, other)
    assert kind == "meeting_cancelled"
    assert text.startswith("تم إلغاء موعدك مع المحامي. الموعد: ")
    event = world.db.scalars(
        select(AuditEvent).where(AuditEvent.action == "meeting.cancelled")
    ).one()
    assert event.actor_id == world.lawyer.user_id
    assert event.after["meeting_id"] == coming["id"]


# --- The limit --------------------------------------------------------------------


def _earlier(world, *ages: timedelta, request=None) -> None:
    request = request or world.request
    world.db.add_all(
        Meeting(
            request_id=request.id,
            client_id=request.client_id,
            lawyer_id=request.lawyer_id,
            starts_at=datetime(2027, 1, 11, 8),
            ends_at=datetime(2027, 1, 11, 8, 30),
            status="cancelled",
            created_at=NOW.replace(tzinfo=None) - age,
        )
        for age in ages
    )
    world.db.commit()


def test_scrum_381_five_bookings_a_day_for_one_request(world) -> None:
    hours = [timedelta(hours=h) for h in (23, 4, 3, 2, 1)]
    _earlier(world, *hours)

    resp = world.book()

    assert resp.status_code == 429, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "booking_limit"
    assert detail["message_ar"].strip()
    assert detail["retry_after_seconds"] == 3600  # the oldest one leaves then
    assert resp.headers["Retry-After"] == "3600"
    # Another request of the same client is not affected.
    world.booked(request=world.accepted())


def test_scrum_381_the_day_moves_with_the_clock(world) -> None:
    _earlier(world, *[timedelta(hours=h) for h in (24, 4, 3, 2, 1)])
    world.booked()
