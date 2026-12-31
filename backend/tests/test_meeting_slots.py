"""The times a client can book (SCRUM-381). Every test has its own fixed clock."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from services.availability.slots import WeeklySlot
from services.meetings.slots import open_slots

CAIRO = ZoneInfo("Africa/Cairo")
MONDAY = date(2027, 1, 11)
SUNDAY_NOON = datetime(2027, 1, 10, 12, tzinfo=CAIRO)


def _weekly(day: date, start: str, end: str) -> WeeklySlot:
    return WeeklySlot.parse(day.weekday(), start, end)


def _cairo(day: date, hhmm: str) -> datetime:
    return datetime.combine(day, time.fromisoformat(hhmm), CAIRO)


def _starts(slots, day: date | None = None) -> list[str]:
    """The local start times, on one day only if given."""
    local = [s.starts_at.astimezone(CAIRO) for s in slots]
    return [f"{t:%H:%M}" for t in local if day in (None, t.date())]


def test_half_hour_meetings_inside_the_weekly_hours() -> None:
    found = open_slots([_weekly(MONDAY, "10:00", "11:30")], [], [], now=SUNDAY_NOON)

    first = found[0]
    assert (first.starts_at, first.ends_at) == (
        datetime(2027, 1, 11, 8, tzinfo=UTC),
        datetime(2027, 1, 11, 8, 30, tzinfo=UTC),
    )
    assert first.starts_at.tzinfo is UTC
    assert _starts(found, MONDAY) == ["10:00", "10:30", "11:00"]
    # Two Mondays in the next 14 days, soonest first.
    assert len(found) == 6
    assert found == sorted(found, key=lambda s: s.starts_at)


@pytest.mark.parametrize(
    "start, end, starts",
    [
        ("10:15", "11:15", ["10:30"]),  # only on the hour or half hour
        ("10:15", "10:45", []),
        ("10:00", "10:15", []),  # too short
        ("00:00", "00:30", ["00:00"]),
        ("22:45", "23:45", ["23:00"]),  # the last end the editor allows
    ],
)
def test_the_edges_of_the_weekly_hours(start, end, starts) -> None:
    found = open_slots([_weekly(MONDAY, start, end)], [], [], now=SUNDAY_NOON)
    assert _starts(found, MONDAY) == starts


def test_touching_hours_count_as_one() -> None:
    weekly = [_weekly(MONDAY, "10:45", "11:30"), _weekly(MONDAY, "10:00", "10:45")]
    found = open_slots(weekly, [], [], now=SUNDAY_NOON)
    assert _starts(found, MONDAY) == ["10:00", "10:30", "11:00"]


def test_time_off_and_booked_meetings_take_every_time_they_touch() -> None:
    time_off = [(_cairo(MONDAY, "10:45"), _cairo(MONDAY, "11:15"))]
    booked = [(_cairo(MONDAY, "12:00"), _cairo(MONDAY, "12:30"))]

    found = open_slots(
        [_weekly(MONDAY, "10:00", "13:00")], time_off, booked, now=SUNDAY_NOON
    )

    # Touching is fine: 11:30 to 12:00 and 12:30 to 13:00 stay open.
    assert _starts(found, MONDAY) == ["10:00", "11:30", "12:30"]


def test_time_off_over_several_days() -> None:
    time_off = [(SUNDAY_NOON, SUNDAY_NOON + timedelta(days=7))]
    found = open_slots(
        [_weekly(MONDAY, "10:00", "10:30")], time_off, [], now=SUNDAY_NOON
    )
    assert [s.starts_at.date() for s in found] == [MONDAY + timedelta(days=7)]


def test_from_four_hours_to_fourteen_days_ahead() -> None:
    every_day = [WeeklySlot(d, time(0), time(23, 45)) for d in range(7)]

    found = open_slots(every_day, [], [], now=SUNDAY_NOON)

    assert found[0].starts_at == SUNDAY_NOON + timedelta(hours=4)
    assert found[-1].starts_at == SUNDAY_NOON + timedelta(days=14)

    a_minute_later = open_slots(
        every_day, [], [], now=SUNDAY_NOON + timedelta(minutes=1)
    )
    assert a_minute_later[0].starts_at == SUNDAY_NOON + timedelta(hours=4, minutes=30)
    assert a_minute_later[-1].starts_at == SUNDAY_NOON + timedelta(days=14)


def test_fourteen_days_are_real_days_when_the_clocks_change() -> None:
    now = datetime(2027, 4, 20, 12, tzinfo=CAIRO)
    every_day = [WeeklySlot(d, time(0), time(23, 45)) for d in range(7)]
    found = open_slots(every_day, [], [], now=now)
    assert found[-1].starts_at - now.astimezone(UTC) == timedelta(days=14)


def test_no_weekly_hours_no_times() -> None:
    assert open_slots([], [], [], now=SUNDAY_NOON) == []


# --- Egypt's clock changes in 2027 ----------------------------------------------


def test_the_same_local_hour_before_and_after_the_clocks_change() -> None:
    wednesday = date(2027, 4, 28)
    found = open_slots(
        [_weekly(wednesday, "10:00", "10:30")],
        [],
        [],
        now=datetime(2027, 4, 27, 12, tzinfo=CAIRO),
    )
    assert _starts(found) == ["10:00", "10:00"]
    assert [s.starts_at.hour for s in found] == [8, 7]  # UTC


def test_the_hour_that_does_not_exist_in_spring() -> None:
    """On Friday 30 April the clocks go from 00:00 to 01:00."""
    friday = date(2027, 4, 30)
    found = open_slots(
        [_weekly(friday, "00:00", "02:00")],
        [],
        [],
        now=datetime(2027, 4, 29, 12, tzinfo=CAIRO),
    )
    assert _starts(found, friday) == ["01:00", "01:30"]
    assert _starts(found, friday + timedelta(days=7)) == [
        "00:00",
        "00:30",
        "01:00",
        "01:30",
    ]


def test_the_hour_that_comes_twice_in_autumn() -> None:
    """On Thursday 28 October the clocks go from 24:00 back to 23:00."""
    thursday = date(2027, 10, 28)
    found = open_slots(
        [_weekly(thursday, "22:00", "23:45")],
        [],
        [],
        now=datetime(2027, 10, 28, 12, tzinfo=CAIRO),
    )
    today = [s for s in found if s.starts_at.astimezone(CAIRO).date() == thursday]
    # 23:00 is offered once, the first time it comes, and lasts 30 minutes.
    assert [s.starts_at.time() for s in today] == [time(19), time(19, 30), time(20)]
    assert all(s.ends_at - s.starts_at == timedelta(minutes=30) for s in today)


def test_a_meeting_in_the_second_23_00_hides_nothing_in_the_first() -> None:
    thursday = date(2027, 10, 28)
    second = datetime(2027, 10, 28, 21, tzinfo=UTC)
    found = open_slots(
        [_weekly(thursday, "23:00", "23:45")],
        [],
        [(second, second + timedelta(minutes=30))],
        now=datetime(2027, 10, 28, 12, tzinfo=CAIRO),
    )
    assert found[0].starts_at == datetime(2027, 10, 28, 20, tzinfo=UTC)
