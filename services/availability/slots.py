"""Weekly time slots: a weekday plus a local start/end time (SCRUM-378).

Used for a lawyer's recurring availability and a client's structured
preferred times. Times are wall-clock times in ``TIMEZONE`` (Africa/Cairo),
never converted to UTC: "Monday 10:00" stays 10:00 across daylight saving.

``weekday``: 0 = Monday ... 6 = Sunday (Python's ``date.weekday()``).
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import time

TIMEZONE = "Africa/Cairo"
GRANULARITY_MINUTES = 15
MAX_SLOTS = 50


class SlotValidationError(ValueError):
    """A slot set is not acceptable (HTTP 422)."""


@dataclass(frozen=True, order=True)
class WeeklySlot:
    weekday: int
    start: time
    end: time

    @classmethod
    def parse(cls, weekday: int, start: str, end: str) -> "WeeklySlot":
        """From ``"HH:MM"`` strings (the API and stored-JSON form)."""
        try:
            return cls(weekday, time.fromisoformat(start), time.fromisoformat(end))
        except (TypeError, ValueError):
            raise SlotValidationError("start and end must be HH:MM") from None

    def as_dict(self) -> dict:
        return {
            "weekday": self.weekday,
            "start": self.start.strftime("%H:%M"),
            "end": self.end.strftime("%H:%M"),
        }


def _on_grid(t: time) -> bool:
    return t.minute % GRANULARITY_MINUTES == 0 and not (t.second or t.microsecond)


def check_slots(slots: Iterable[WeeklySlot]) -> list[WeeklySlot]:
    """The slots sorted by weekday and start; SlotValidationError unless every
    slot has 0 <= weekday <= 6, start < end, both on a 15-minute boundary, no
    two slots on the same weekday overlap (touching is fine), and there are at
    most ``MAX_SLOTS``."""
    ordered = sorted(slots)
    if len(ordered) > MAX_SLOTS:
        raise SlotValidationError(f"At most {MAX_SLOTS} slots")
    for slot in ordered:
        if not 0 <= slot.weekday <= 6:
            raise SlotValidationError("weekday must be 0 (Monday) to 6 (Sunday)")
        if slot.start.tzinfo or slot.end.tzinfo:
            raise SlotValidationError("Times are local (Africa/Cairo), no offset")
        if not (_on_grid(slot.start) and _on_grid(slot.end)):
            raise SlotValidationError(
                f"Times must be on a {GRANULARITY_MINUTES}-minute boundary"
            )
        if slot.start >= slot.end:
            raise SlotValidationError("start must be before end")
    for prev, cur in zip(ordered, ordered[1:], strict=False):
        if prev.weekday == cur.weekday and cur.start < prev.end:
            raise SlotValidationError(f"Slots overlap on weekday {cur.weekday}")
    return ordered
