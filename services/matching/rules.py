"""The matching rules (SCRUM-352, PRD C7, story SCRUM-255).

1. Niche: only lawyers who list the intake's niche. If the intake has no niche
   (or "unsure"), nobody is filtered out and the list says so.
2. Budget: a lawyer fits when their lowest fee is within the client's budget.
   No readable budget -> no filter, and the list says so. Nobody fits -> the
   ``NEAREST_COUNT`` lawyers whose lowest fee is closest, with a note.
   Nobody has a fee at all -> those lawyers, with a different note.
3. Order: rating (highest first, unrated last), then the next free weekly
   slot (soonest first, no slots last; time off is skipped), then the lawyer
   id so ties never change order. Nearest matches are ordered by how close
   their fee is first.

Nothing else (experience, city, fees, sign-up date, payment) moves a lawyer up:
there is no paid placement.
"""

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from services.availability.slots import TIMEZONE, WeeklySlot
from services.intake.niches import Niche

NEAREST_COUNT = 3
# How far ahead to look for a free slot; blocks are at most a year ahead.
HORIZON_DAYS = 372

RANKING_RULE_AR = (
    "نعرض المحامين المتخصصين في نوع قضيتك وفي حدود ميزانيتك. الترتيب حسب "
    "التقييم أولًا، ثم أقرب موعد متاح. لا يوجد ترتيب مدفوع."
)

NOTES_AR: dict[str, str] = {
    "niche_unknown": "نوع القضية غير محدد، فنعرض المحامين في كل التخصصات.",
    "no_niche_match": "لا يوجد حاليًا محامٍ متاح في هذا التخصص.",
    "budget_unknown": "لم نقرأ مبلغًا محددًا في ميزانيتك، فلم نستبعد أحدًا بسبب الأتعاب.",
    "no_budget_fit": "لا يوجد محامٍ في حدود ميزانيتك، فنعرض الأقرب لها.",
    "no_fee_info": (
        "لم يحدد المحامون في هذا التخصص أتعابهم بعد، فنعرضهم دون مقارنة بميزانيتك."
    ),
}


@dataclass(frozen=True, kw_only=True)
class Candidate:
    """A verified lawyer's profile fields the rules may use."""

    id: uuid.UUID
    niches: tuple[str, ...]
    fee_min: int | None
    fee_max: int | None
    years_experience: int | None
    city: str | None
    rating: float | None
    slots: tuple[WeeklySlot, ...]
    # Time off as (start, end) instants; naive values are UTC.
    blocks: tuple[tuple[datetime, datetime], ...] = ()

    @property
    def lowest_fee(self) -> int | None:
        return self.fee_min if self.fee_min is not None else self.fee_max


@dataclass(frozen=True)
class Criteria:
    niche: str | None
    budget_max: int | None


@dataclass(frozen=True)
class Match:
    candidate: Candidate
    niche_match: bool  # True only when a known niche was matched
    within_budget: bool | None  # None: no budget to compare with
    nearest: bool  # shown only because nobody fit the budget
    next_slot_minutes: int | None


@dataclass(frozen=True)
class MatchResult:
    matches: list[Match]
    notes: list[str] = field(default_factory=list)  # keys of NOTES_AR


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def next_free_slot_minutes(
    slots: Iterable[WeeklySlot],
    now: datetime,
    blocks: Iterable[tuple[datetime, datetime]] = (),
) -> int | None:
    """Minutes from ``now`` to the first free moment in a weekly slot (0 if
    ``now`` is inside one), skipping time off. Slots are Cairo wall-clock
    times. None without slots, or if time off covers every slot in the next
    ``HORIZON_DAYS`` days."""
    by_day: dict[int, list[WeeklySlot]] = {}
    for slot in sorted(slots):
        by_day.setdefault(slot.weekday, []).append(slot)
    if not by_day:
        return None
    now = _aware(now)
    off = sorted((_aware(a), _aware(b)) for a, b in blocks)
    cairo = ZoneInfo(TIMEZONE)
    today = now.astimezone(cairo).date()
    for offset in range(HORIZON_DAYS):
        day = today + timedelta(days=offset)
        for slot in by_day.get(day.weekday(), ()):
            free = max(now, datetime.combine(day, slot.start, tzinfo=cairo))
            slot_end = datetime.combine(day, slot.end, tzinfo=cairo)
            for off_start, off_end in off:  # sorted: push past each block in turn
                if off_start <= free < off_end:
                    free = off_end
            if free < slot_end:
                return int((free - now).total_seconds() // 60)
    return None


def _rank_key(match: Match) -> tuple:
    rating = match.candidate.rating
    slot = match.next_slot_minutes
    return (
        rating is None,
        -(rating or 0),
        slot is None,
        slot or 0,
        match.candidate.id,
    )


def match_lawyers(
    candidates: Sequence[Candidate], criteria: Criteria, *, now: datetime
) -> MatchResult:
    notes: list[str] = []
    known_niche = criteria.niche not in (None, "", Niche.UNSURE.value)
    if known_niche:
        pool = [c for c in candidates if criteria.niche in c.niches]
        if not pool:
            return MatchResult([], ["no_niche_match"])
    else:
        pool = list(candidates)
        notes.append("niche_unknown")

    def make(c: Candidate, within: bool | None, nearest: bool = False) -> Match:
        return Match(
            candidate=c,
            niche_match=known_niche,
            within_budget=within,
            nearest=nearest,
            next_slot_minutes=next_free_slot_minutes(c.slots, now, c.blocks),
        )

    budget = criteria.budget_max
    if budget is None:
        notes.append("budget_unknown")
        return MatchResult(sorted((make(c, None) for c in pool), key=_rank_key), notes)

    fitting = [c for c in pool if c.lowest_fee is not None and c.lowest_fee <= budget]
    if fitting:
        return MatchResult(
            sorted((make(c, True) for c in fitting), key=_rank_key), notes
        )

    priced = [make(c, False, nearest=True) for c in pool if c.lowest_fee is not None]
    if not priced:  # nobody in the pool has set fees: show them, unjudged
        notes.append("no_fee_info")
        return MatchResult(sorted((make(c, None) for c in pool), key=_rank_key), notes)
    priced.sort(key=lambda m: (m.candidate.lowest_fee - budget, _rank_key(m)))
    notes.append("no_budget_fit")
    return MatchResult(priced[:NEAREST_COUNT], notes)
