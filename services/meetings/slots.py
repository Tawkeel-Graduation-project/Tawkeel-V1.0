"""The times a lawyer can be booked (SCRUM-381).

The one place that turns weekly hours into real times: the list a client picks
from (SCRUM-380) and the check when they book both use ``open_slots``, so the
two can't disagree.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from services.availability.slots import TIMEZONE, WeeklySlot

MEETING_LENGTH = timedelta(minutes=30)  # also the step between start times
MIN_NOTICE = timedelta(hours=4)
MAX_AHEAD = timedelta(days=14)
_STEP = MEETING_LENGTH.seconds // 60

Busy = Iterable[tuple[datetime, datetime]]


@dataclass(frozen=True)
class OpenSlot:
    """Both in UTC."""

    starts_at: datetime
    ends_at: datetime


def _minutes(t: time) -> int:
    return t.hour * 60 + t.minute


def _starts_by_weekday(weekly: Iterable[WeeklySlot]) -> dict[int, list[time]]:
    """Every local start on the hour or half hour with room for a whole meeting.
    Hours that touch (10:00-10:45, 10:45-12:00) count as one."""
    hours: dict[int, list[list[int]]] = {}
    for slot in sorted(weekly):
        day = hours.setdefault(slot.weekday, [])
        start, end = _minutes(slot.start), _minutes(slot.end)
        if day and day[-1][1] == start:
            day[-1][1] = end
        else:
            day.append([start, end])
    return {
        weekday: [
            time(minute // 60, minute % 60)
            for start, end in day
            for minute in range(-(-start // _STEP) * _STEP, end - _STEP + 1, _STEP)
        ]
        for weekday, day in hours.items()
    }


def open_slots(
    weekly: Iterable[WeeklySlot], time_off: Busy, booked: Busy, *, now: datetime
) -> list[OpenSlot]:
    """The free times from ``MIN_NOTICE`` to ``MAX_AHEAD`` after ``now``, soonest
    first. ``weekly`` is in Cairo wall-clock time; every datetime needs a
    timezone.

    When the clocks go forward, times that don't exist that night are left out;
    when they go back, a time that comes twice is offered the first time only.
    """
    starts = _starts_by_weekday(weekly)
    busy = [*time_off, *booked]
    cairo = ZoneInfo(TIMEZONE)
    now = now.astimezone(UTC)  # adding days to a local time ignores clock changes
    first, last = now + MIN_NOTICE, now + MAX_AHEAD
    day = first.astimezone(cairo).date()
    found = []
    while day <= last.astimezone(cairo).date():
        for start in starts.get(day.weekday(), ()):
            local = datetime.combine(day, start, cairo)
            starts_at = local.astimezone(UTC)
            ends_at = starts_at + MEETING_LENGTH
            exists = starts_at.astimezone(cairo).time() == start
            if (
                exists
                and first <= starts_at <= last
                and not any(a < ends_at and starts_at < b for a, b in busy)
            ):
                found.append(OpenSlot(starts_at, ends_at))
        day += timedelta(days=1)
    return found
