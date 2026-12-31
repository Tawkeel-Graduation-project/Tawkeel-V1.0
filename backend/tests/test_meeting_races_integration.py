"""Bookings against everything that can happen at the same moment (SCRUM-381,
SCRUM-506). Really committed, each call on its own connection.

``calls.meet`` stops one call in the middle until the other waits for its locks,
so those races happen every time; the ``storm`` tests let the calls run freely.
"""

import threading
import uuid
from collections import Counter
from datetime import UTC, datetime, time, timedelta

import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session
from test_request_limits_and_deletion_integration import (  # skips without a database
    calls,  # noqa: F401 - fixtures
    engine,  # noqa: F401
    people,  # noqa: F401
)

from app.core.timestamps import utc_clock
from app.db.models import (
    AvailabilityBlock,
    AvailabilitySlot,
    Meeting,
    Notification,
    Request,
)
from app.main import app

NOW = datetime(2027, 1, 10, 10, tzinfo=UTC)  # Sunday, 12:00 in Cairo
MONDAY_TEN = datetime(2027, 1, 11, 8, tzinfo=UTC)  # 10:00 in Cairo
HALF_HOUR = timedelta(minutes=30)
OFF = {"start_at": "2027-01-11T08:00:00Z", "end_at": "2027-01-11T09:00:00Z"}

LOCKS_PROFILE = ("FROM lawyer_profiles", "FOR NO KEY UPDATE")
LOCKS_CLIENT = ("FROM users", "FOR NO KEY UPDATE")
SAVES = ("INSERT INTO meetings",)
CANCELS = ("UPDATE meetings",)
DELETION_LOCKS_USER = ("FROM users", "FOR UPDATE")


class Desk:
    """``calls`` with accepted requests and lawyers free on Monday, 10:00-13:00.

    The requests have no case, as before SCRUM-359, so that a lawyer may delete
    their account with a meeting still to come."""

    def __init__(self, calls) -> None:  # noqa: F811
        self.calls, self.engine = calls, calls.engine
        self.client, self.lawyer, self.profile = (
            calls.client,
            calls.lawyer,
            calls.profile,
        )
        self.profiles = []
        self.open_mondays(self.profile)
        self.request = self.accepted()

    def open_mondays(self, profile) -> None:
        self.profiles.append(profile)
        with Session(self.engine) as db:
            db.add(
                AvailabilitySlot(
                    lawyer_id=profile,
                    weekday=0,
                    start_time=time(10),
                    end_time=time(13),
                )
            )
            db.commit()

    def new_lawyer(self) -> uuid.UUID:
        profile = self.calls.new_lawyer()[1]
        self.open_mondays(profile)
        return profile

    def accepted(self, client=None, profile=None) -> uuid.UUID:
        with Session(self.engine) as db:
            request = Request(
                client_id=client or self.client,
                lawyer_id=profile or self.profile,
                status="accepted",
            )
            db.add(request)
            db.commit()
            return request.id

    def book(self, request=None, start=MONDAY_TEN, who=None):
        return self.calls.post(
            who or self.client,
            f"/client/requests/{request or self.request}/meeting",
            {"starts_at": start.isoformat()},
        )

    def booked(self, *args, **kwargs) -> str:
        resp = self.book(*args, **kwargs)
        assert resp.status_code == 201, resp.text
        return resp.json()["id"]

    def cancel(self, meeting, side="client"):
        who = getattr(self, side)
        return self.calls.post(who, f"/{side}/meetings/{meeting}/cancel")

    def take_off(self):
        return self.calls.post(self.lawyer, "/lawyer/availability/blocks", OFF)

    def close_mondays(self):
        return self.calls.http.put(
            "/lawyer/availability/slots",
            json={"slots": []},
            headers={"who": str(self.lawyer)},
        )

    def delete(self, side):
        return self.calls.delete(getattr(self, side))

    def meetings(self) -> dict[str, str]:
        """id -> status, of every meeting there is with this lawyer"""
        with Session(self.engine) as db:
            rows = db.execute(
                select(Meeting.id, Meeting.status).where(
                    Meeting.lawyer_id == self.profile
                )
            )
            return {str(id_): status for id_, status in rows}

    def told(self, side) -> Counter:
        with Session(self.engine) as db:
            return Counter(
                db.scalars(
                    select(Notification.type).where(
                        Notification.user_id == getattr(self, side),
                        Notification.type.like("meeting_%"),
                    )
                )
            )


@pytest.fixture
def desk(calls):  # noqa: F811
    app.dependency_overrides[utc_clock] = lambda: NOW
    desk = Desk(calls)
    yield desk
    with Session(desk.engine) as db:
        for model in (AvailabilitySlot, AvailabilityBlock):
            db.execute(delete(model).where(model.lawyer_id.in_(desk.profiles)))
        db.commit()


def code(resp) -> str | int:
    """The status when it worked, or else the code of the refusal."""
    if resp.status_code != 409:
        return resp.status_code
    return resp.json()["detail"]["code"]


# --- Two bookings ------------------------------------------------------------------


@pytest.mark.parametrize("at", [LOCKS_PROFILE, SAVES])
def test_scrum_381_two_clients_one_time(desk, at) -> None:
    other = desk.calls.people("client")
    theirs = desk.accepted(client=other)

    answers = desk.calls.meet(
        "meeting", desk.book, lambda: desk.book(theirs, who=other), at=at
    )

    assert [code(a) for a in answers] == [201, "slot_taken"]
    assert list(desk.meetings().values()) == ["booked"]


@pytest.mark.parametrize("at", [LOCKS_CLIENT, SAVES])
def test_scrum_381_one_client_two_lawyers(desk, at) -> None:
    elsewhere = desk.accepted(profile=desk.new_lawyer())
    answers = desk.calls.meet("meeting", desk.book, lambda: desk.book(elsewhere), at=at)
    assert [code(a) for a in answers] == [201, "client_busy"]


@pytest.mark.parametrize("at", [LOCKS_PROFILE, SAVES])
def test_scrum_381_a_double_click_is_one_meeting(desk, at) -> None:
    first, second = desk.calls.meet("meeting", desk.book, desk.book, at=at)
    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json() == second.json()
    assert desk.told("lawyer") == {"meeting_booked": 1}


def test_scrum_381_one_request_two_times(desk) -> None:
    answers = desk.calls.meet(
        "meeting",
        desk.book,
        lambda: desk.book(start=MONDAY_TEN + HALF_HOUR),
        at=SAVES,
    )
    assert [code(a) for a in answers] == [201, "meeting_exists"]


# --- The lawyer changes something --------------------------------------------------


def test_scrum_381_booking_then_time_off(desk) -> None:
    answers = desk.calls.meet("meeting", desk.book, desk.take_off, at=SAVES)
    assert [code(a) for a in answers] == [201, "block_overlaps_meetings"]


def test_scrum_381_time_off_then_booking(desk) -> None:
    answers = desk.calls.meet(
        "blocks", desk.take_off, desk.book, at=("INSERT INTO availability_blocks",)
    )
    assert [code(a) for a in answers] == [201, "slot_unavailable"]


def test_scrum_381_booking_then_new_hours(desk) -> None:
    answers = desk.calls.meet("meeting", desk.book, desk.close_mondays, at=SAVES)
    assert [code(a) for a in answers] == [201, 200]
    assert list(desk.meetings().values()) == ["booked"]


def test_scrum_381_new_hours_then_booking(desk) -> None:
    answers = desk.calls.meet(
        "slots", desk.close_mondays, desk.book, at=("DELETE FROM availability_slots",)
    )
    assert [code(a) for a in answers] == [200, "slot_unavailable"]


def test_scrum_381_booking_then_unverify(desk) -> None:
    answers = desk.calls.meet("meeting", desk.book, desk.calls.unverify, at=SAVES)
    assert [code(a) for a in answers] == [201, 200]
    assert list(desk.meetings().values()) == ["booked"]


def test_scrum_381_unverify_then_booking(desk) -> None:
    answers = desk.calls.meet(
        "unverify", desk.calls.unverify, desk.book, at=("UPDATE lawyer_profiles",)
    )
    assert [code(a) for a in answers] == [200, "lawyer_unavailable"]


# --- Cancelling --------------------------------------------------------------------


@pytest.mark.parametrize("side", ["client", "lawyer"])
def test_scrum_506_cancel_then_someone_else_books(desk, side) -> None:
    meeting = desk.booked()
    other = desk.calls.people("client")
    theirs = desk.accepted(client=other)
    answers = desk.calls.meet(
        "cancel",
        lambda: desk.cancel(meeting, side),
        lambda: desk.book(theirs, who=other),
        at=CANCELS,
    )
    assert [code(a) for a in answers] == [200, 201]


def test_scrum_506_someone_else_books_just_before_the_cancel(desk) -> None:
    meeting = desk.booked()
    other = desk.calls.people("client")
    theirs = desk.accepted(client=other)
    answers = desk.calls.meet(
        "meeting",
        lambda: desk.book(theirs, who=other),
        lambda: desk.cancel(meeting),
        at=LOCKS_PROFILE,
    )
    assert [code(a) for a in answers] == ["slot_taken", 200]


def test_scrum_506_both_cancel_and_one_is_told(desk) -> None:
    meeting = desk.booked()
    answers = desk.calls.meet(
        "cancel",
        lambda: desk.cancel(meeting, "client"),
        lambda: desk.cancel(meeting, "lawyer"),
        at=LOCKS_PROFILE,
    )
    assert [code(a) for a in answers] == [200, 200]
    assert desk.told("lawyer") == {"meeting_booked": 1, "meeting_cancelled": 1}
    assert desk.told("client") == {}


# --- Deleted accounts ----------------------------------------------------------------

SIDES = ["client", "lawyer"]
# Whoever waits first is the one PostgreSQL fails in a deadlock (after 1 s).
HOLDS = [0, 1.3]


@pytest.mark.parametrize("hold", HOLDS)
@pytest.mark.parametrize("deletes", SIDES)
def test_scrum_381_booking_then_deletion(desk, deletes, hold) -> None:
    booking, deletion = desk.calls.meet(
        "meeting", desk.book, lambda: desk.delete(deletes), at=SAVES, hold=hold
    )
    assert (booking.status_code, deletion.status_code) == (201, 200), deletion.text
    if deletes == "client":
        assert desk.meetings() == {}
        # The booking's own notification went with the request.
        assert desk.told("lawyer") == {"meeting_cancelled": 1}
    else:
        assert list(desk.meetings().values()) == ["cancelled"]
        assert desk.told("client") == {"meeting_cancelled": 1}


@pytest.mark.parametrize("hold", HOLDS)
@pytest.mark.parametrize("deletes", SIDES)
def test_scrum_381_deletion_then_booking(desk, deletes, hold) -> None:
    deletion, booking = desk.calls.meet(
        "delete-data",
        lambda: desk.delete(deletes),
        desk.book,
        at=DELETION_LOCKS_USER,
        hold=hold,
    )
    assert deletion.status_code == 200, deletion.text
    assert code(booking) == (401 if deletes == "client" else "lawyer_unavailable")
    assert desk.meetings() == {}


@pytest.mark.parametrize("hold", HOLDS)
@pytest.mark.parametrize("deletes", SIDES)
@pytest.mark.parametrize("cancels", SIDES)
def test_scrum_506_cancel_then_deletion(desk, cancels, deletes, hold) -> None:
    meeting = desk.booked()
    answers = desk.calls.meet(
        "cancel",
        lambda: desk.cancel(meeting, cancels),
        lambda: desk.delete(deletes),
        at=CANCELS,
        hold=hold,
    )
    assert [a.status_code for a in answers] == [200, 200]
    gone = deletes == "client"
    assert desk.meetings() == ({} if gone else {meeting: "cancelled"})


@pytest.mark.parametrize("hold", HOLDS)
@pytest.mark.parametrize("deletes", SIDES)
@pytest.mark.parametrize("cancels", SIDES)
def test_scrum_506_deletion_then_cancel(desk, cancels, deletes, hold) -> None:
    meeting = desk.booked()
    deletion, cancel = desk.calls.meet(
        "delete-data",
        lambda: desk.delete(deletes),
        lambda: desk.cancel(meeting, cancels),
        at=DELETION_LOCKS_USER,
        hold=hold,
    )
    assert deletion.status_code == 200, deletion.text
    if deletes == "lawyer":
        assert code(cancel) == 200  # it was cancelled already
        assert desk.told("client") == {"meeting_cancelled": 1}
    else:  # their own account is gone, or the lawyer's meeting is
        assert code(cancel) == (401 if cancels == "client" else 404)
        assert desk.told("lawyer") == {"meeting_cancelled": 1}


@pytest.mark.parametrize("hold", HOLDS)
@pytest.mark.parametrize("first", SIDES)
def test_scrum_381_both_delete_with_a_meeting_booked(desk, first, hold) -> None:
    desk.booked()
    second = "lawyer" if first == "client" else "client"
    answers = desk.calls.meet(
        "delete-data",
        lambda: desk.delete(first),
        lambda: desk.delete(second),
        at=DELETION_LOCKS_USER,
        hold=hold,
    )
    assert [a.status_code for a in answers] == [200, 200]
    assert desk.meetings() == {}


# --- All at once -------------------------------------------------------------------


def storm(*jobs) -> list:
    """Every job on its own thread, started together; what each returned."""
    start = threading.Barrier(len(jobs))
    results: list = [None] * len(jobs)

    def run(i: int, job) -> None:
        start.wait()
        results[i] = job()

    threads = [threading.Thread(target=run, args=job) for job in enumerate(jobs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads)
    return results


def test_scrum_381_eight_clients_want_one_time(desk) -> None:
    clients = [desk.calls.people("client") for _ in range(8)]
    requests = [(c, desk.accepted(client=c)) for c in clients]
    answers = storm(*(lambda c=c, r=r: code(desk.book(r, who=c)) for c, r in requests))
    assert Counter(answers) == {201: 1, "slot_taken": 7}


def test_scrum_381_five_a_day_when_all_ask_at_once(desk) -> None:
    """Six tabs of one client, each booking and cancelling in a loop."""

    def tab() -> Counter:
        seen = Counter()
        while True:
            resp = desk.book()
            seen[code(resp)] += 1
            if resp.status_code == 429:
                return seen
            if resp.status_code in (200, 201):
                assert desk.cancel(resp.json()["id"]).status_code == 200

    seen = sum(storm(*[tab] * 6), Counter())
    assert seen[201] == 5
    assert set(seen) <= {200, 201, 429}, seen
    assert len(desk.meetings()) == 5
    assert set(desk.meetings().values()) == {"cancelled"}


def test_scrum_381_everyone_books_and_cancels_everywhere(desk) -> None:
    """Four clients and three lawyers over three times: no error, no deadlock,
    and never two meetings at one time for anyone."""
    clients = [desk.client, *(desk.calls.people("client") for _ in range(3))]
    lawyers = [desk.profile, desk.new_lawyer(), desk.new_lawyer()]
    requests = {
        (c, p): desk.accepted(client=c, profile=p) for c in clients for p in lawyers
    }

    def go(client, step: int) -> set:
        seen = set()
        for i in range(9):
            profile = lawyers[(i * step + step) % 3]
            start = MONDAY_TEN + HALF_HOUR * ((i + step) % 3)
            resp = desk.book(requests[client, profile], start, who=client)
            seen.add(code(resp))
            if resp.status_code == 201 and i % 2:
                path = f"/client/meetings/{resp.json()['id']}/cancel"
                seen.add(code(desk.calls.post(client, path)))
        return seen

    seen = set().union(
        *storm(*(lambda c=c, s=s: go(c, s) for c in clients for s in (1, 2)))
    )

    assert seen <= {200, 201, 429, "meeting_exists", "slot_taken", "client_busy"}
    with Session(desk.engine) as db:
        assert db.scalar(
            select(func.count()).select_from(Meeting).where(Meeting.status == "booked")
        )
        overlaps = db.scalar(
            text(
                "SELECT count(*) FROM meetings a JOIN meetings b ON a.id < b.id "
                "AND (a.lawyer_id = b.lawyer_id OR a.client_id = b.client_id) "
                "AND a.starts_at < b.ends_at AND b.starts_at < a.ends_at "
                "WHERE a.status = 'booked' AND b.status = 'booked'"
            )
        )
        assert overlaps == 0
