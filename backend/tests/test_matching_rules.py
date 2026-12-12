"""Deterministic lawyer matching (SCRUM-352, PRD C7, story SCRUM-255).

Acceptance criteria (SCRUM-255): filters by niche and budget, availability
optional; no paid placement; unit tests for the rules. Decisions on
SCRUM-352: sort by rating then the next free slot, ties by lawyer id; the
budget is read from the intake's free text by code (no LLM); nobody in the
budget -> the nearest matches with a note.
"""

import uuid
from datetime import datetime, time
from zoneinfo import ZoneInfo

import pytest
from services.availability.slots import WeeklySlot
from services.matching.budget import parse_budget
from services.matching.rules import (
    NEAREST_COUNT,
    Candidate,
    Criteria,
    match_lawyers,
    next_free_slot_minutes,
)

CAIRO = ZoneInfo("Africa/Cairo")
# Monday 10:00 in Cairo (weekday 0 = Monday, like the availability tables).
NOW = datetime(2026, 12, 7, 10, 0, tzinfo=CAIRO)


def _id(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


def lawyer(
    n: int,
    niches=("labor",),
    fee_min: int | None = 300,
    fee_max: int | None = 600,
    rating: float | None = None,
    slots=(),
) -> Candidate:
    return Candidate(
        id=_id(n),
        niches=tuple(niches),
        fee_min=fee_min,
        fee_max=fee_max,
        years_experience=5,
        city="القاهرة",
        rating=rating,
        slots=tuple(slots),
    )


def ids(result) -> list[int]:
    return [m.candidate.id.int for m in result.matches]


# --- budget from free text (no LLM) -------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("حوالي 5000 جنيه", 5000),
        ("حوالي ٥٠٠٠", 5000),  # Arabic-Indic digits
        ("من 3000 لـ 6000", 6000),  # a range: the most the client can pay
        ("من ٣٠٠٠ إلى ٦٠٠٠ جنيه", 6000),
        ("3,000", 3000),  # thousands separator
        ("٣٬٥٠٠ جنيه", 3500),  # Arabic thousands separator
        ("5 آلاف", 5000),
        ("حوالي ٣ ألاف", 3000),  # common spelling with hamza
        ("1.5 ألف", 1500),
        ("5.000 جنيه", 5000),  # dot as thousands separator
        ("5k", 5000),
        # Review fix: the start of the next word is not "thousand".
        ("5000 كل شهر", 5000),
        ("٥٠٠٠ كده تقريبا", 5000),
        ("5000 الفلوس اللي معايا", 5000),
        # Review fix: a year or a phone number is not the budget.
        ("ميزانيتي 500 جنيه ومحتاج قبل 2027", 500),
        ("اتصل 01012345678", None),
        # Review fix: a lone "ألف" is one thousand.
        ("من ٥٠٠ إلى ألف", 1000),
        ("من 500 لألف", 1000),
        ("ألف جنيه", 1000),
        ("الف", 1000),
        ("5 ألف", 5000),  # still x1000 after a number, not 5000 and 1000
        ("ألف وخمسمية", 1000),  # "خمسمية" is a number word: not guessed
        ("ألفين جنيه", None),  # number words are not guessed
        ("مش عارف الفلوس", None),  # "الف" inside a word is not "thousand"
        ("مش عارف", None),
        ("", None),
        (None, None),
        ("حاجة بسيطة", None),
    ],
)
def test_scrum_352_budget_is_read_from_free_text(text, expected) -> None:
    assert parse_budget(text) == expected


def test_scrum_352_tiny_numbers_are_not_a_budget() -> None:
    """'2 جلسة' or a day of the month is not an amount of money."""
    assert parse_budget("2 جلسات") is None


# --- filters --------------------------------------------------------------------


def test_scrum_352_filters_by_niche() -> None:
    result = match_lawyers(
        [lawyer(1, niches=("labor",)), lawyer(2, niches=("criminal",))],
        Criteria(niche="labor", budget_max=None),
        now=NOW,
    )
    assert ids(result) == [1]
    assert result.matches[0].niche_match is True


@pytest.mark.parametrize("niche", [None, "unsure"])
def test_scrum_352_unknown_niche_does_not_filter_and_says_so(niche) -> None:
    result = match_lawyers(
        [lawyer(1, niches=("labor",)), lawyer(2, niches=("criminal",))],
        Criteria(niche=niche, budget_max=None),
        now=NOW,
    )
    assert sorted(ids(result)) == [1, 2]
    assert "niche_unknown" in result.notes


def test_scrum_352_no_lawyer_in_the_niche_returns_none_with_a_note() -> None:
    result = match_lawyers(
        [lawyer(1, niches=("criminal",))],
        Criteria(niche="labor", budget_max=None),
        now=NOW,
    )
    assert result.matches == []
    assert "no_niche_match" in result.notes


def test_scrum_352_filters_by_budget_using_the_lowest_fee() -> None:
    """A lawyer fits when their lowest fee is within what the client can pay."""
    result = match_lawyers(
        [lawyer(1, fee_min=300, fee_max=600), lawyer(2, fee_min=800, fee_max=1500)],
        Criteria(niche="labor", budget_max=500),
        now=NOW,
    )
    assert ids(result) == [1]
    assert result.matches[0].within_budget is True


def test_scrum_352_unreadable_budget_skips_the_filter_and_says_so() -> None:
    result = match_lawyers(
        [lawyer(1, fee_min=300), lawyer(2, fee_min=5000)],
        Criteria(niche="labor", budget_max=None),
        now=NOW,
    )
    assert sorted(ids(result)) == [1, 2]
    assert "budget_unknown" in result.notes
    assert all(m.within_budget is None for m in result.matches)


def test_scrum_352_nobody_in_budget_shows_the_nearest_with_a_note() -> None:
    """PRD C7 edge: no lawyer fits the budget -> nearest matches with a note."""
    result = match_lawyers(
        [
            lawyer(1, fee_min=2000),
            lawyer(2, fee_min=900),
            lawyer(3, fee_min=1200),
            lawyer(4, fee_min=5000),
            lawyer(5, fee_min=None, fee_max=None),  # no fees: can't be "near"
        ],
        Criteria(niche="labor", budget_max=500),
        now=NOW,
    )
    assert "no_budget_fit" in result.notes
    assert ids(result) == [2, 3, 1][:NEAREST_COUNT]
    assert all(m.within_budget is False and m.nearest for m in result.matches)


def test_scrum_352_nobody_has_fees_shows_them_unjudged_with_a_note() -> None:
    """Review fix: not an empty list under a "showing the nearest" note."""
    result = match_lawyers(
        [lawyer(1, fee_min=None, fee_max=None)],
        Criteria(niche="labor", budget_max=500),
        now=NOW,
    )
    assert ids(result) == [1]
    assert result.notes == ["no_fee_info"]
    assert result.matches[0].within_budget is None


def test_scrum_352_lawyer_without_fees_is_not_claimed_to_fit_the_budget() -> None:
    result = match_lawyers(
        [lawyer(1, fee_min=None, fee_max=None), lawyer(2, fee_min=300)],
        Criteria(niche="labor", budget_max=500),
        now=NOW,
    )
    assert ids(result) == [2]


# --- ranking ----------------------------------------------------------------------


def test_scrum_352_sorts_by_rating_with_unrated_last() -> None:
    result = match_lawyers(
        [lawyer(1, rating=None), lawyer(2, rating=4.0), lawyer(3, rating=4.8)],
        Criteria(niche="labor", budget_max=None),
        now=NOW,
    )
    assert ids(result) == [3, 2, 1]


def test_scrum_352_same_rating_sorts_by_next_free_slot() -> None:
    soon = [WeeklySlot(0, time(12), time(14))]  # today 12:00
    later = [WeeklySlot(3, time(9), time(12))]  # Thursday
    result = match_lawyers(
        [
            lawyer(1, rating=4.5, slots=()),  # no availability: last
            lawyer(2, rating=4.5, slots=later),
            lawyer(3, rating=4.5, slots=soon),
        ],
        Criteria(niche="labor", budget_max=None),
        now=NOW,
    )
    assert ids(result) == [3, 2, 1]


def test_scrum_352_nobody_rated_sorts_by_next_free_slot() -> None:
    """Ratings stay NULL until reviews exist (SCRUM-579): with nobody rated,
    the next free slot decides the order, then the id."""
    soon = [WeeklySlot(0, time(12), time(14))]  # today 12:00
    later = [WeeklySlot(3, time(9), time(12))]  # Thursday
    result = match_lawyers(
        [
            lawyer(1, slots=()),  # no availability: last
            lawyer(2, slots=later),
            lawyer(4, slots=soon),
            lawyer(3, slots=soon),
        ],
        Criteria(niche="labor", budget_max=None),
        now=NOW,
    )
    assert ids(result) == [3, 4, 2, 1]


def test_scrum_352_ties_are_broken_by_id_so_the_order_never_changes() -> None:
    candidates = [lawyer(n, rating=4.0) for n in (5, 2, 9, 1)]
    first = match_lawyers(candidates, Criteria("labor", None), now=NOW)
    again = match_lawyers(list(reversed(candidates)), Criteria("labor", None), now=NOW)
    assert ids(first) == ids(again) == [1, 2, 5, 9]


def test_scrum_352_no_other_field_changes_the_order() -> None:
    """No paid placement: experience, city and fees never move a lawyer up."""
    a = lawyer(1, rating=4.0)
    b = Candidate(
        id=_id(2),
        niches=("labor",),
        fee_min=100,
        fee_max=200,
        years_experience=40,
        city="الإسكندرية",
        rating=4.0,
        slots=(),
    )
    result = match_lawyers([b, a], Criteria("labor", None), now=NOW)
    assert ids(result) == [1, 2]


# --- next free slot -----------------------------------------------------------------


def test_scrum_352_next_free_slot_inside_a_slot_is_now() -> None:
    assert next_free_slot_minutes([WeeklySlot(0, time(9), time(11))], NOW) == 0


def test_scrum_352_next_free_slot_later_today() -> None:
    assert next_free_slot_minutes([WeeklySlot(0, time(12), time(13))], NOW) == 120


def test_scrum_352_next_free_slot_wraps_to_next_week() -> None:
    """Monday 08:00-09:00 has passed at Monday 10:00: next Monday."""
    slots = [WeeklySlot(0, time(8), time(9))]
    assert next_free_slot_minutes(slots, NOW) == 7 * 24 * 60 - 120


def test_scrum_352_next_free_slot_uses_cairo_time() -> None:
    """08:00 UTC is 10:00 in Cairo (winter, UTC+2)."""
    utc_now = datetime(2026, 12, 7, 8, 0, tzinfo=ZoneInfo("UTC"))
    assert next_free_slot_minutes([WeeklySlot(0, time(12), time(13))], utc_now) == 120


def test_scrum_352_time_off_is_skipped() -> None:
    """Review fix: a lawyer on leave is not "available soonest"."""
    slots = [WeeklySlot(0, time(12), time(14)), WeeklySlot(3, time(9), time(12))]
    # Off all of today: the next free moment is Thursday 09:00.
    off = [(NOW.replace(hour=0), NOW.replace(hour=23, minute=59))]
    assert next_free_slot_minutes(slots, NOW, off) == 3 * 24 * 60 - 60


def test_scrum_352_time_off_inside_a_slot_moves_to_its_end() -> None:
    slots = [WeeklySlot(0, time(12), time(14))]
    off = [(NOW.replace(hour=11), NOW.replace(hour=13))]
    assert next_free_slot_minutes(slots, NOW, off) == 180  # 13:00


def test_scrum_352_naive_time_off_is_read_as_utc() -> None:
    slots = [WeeklySlot(0, time(12), time(14))]
    off = [(datetime(2026, 12, 7, 9, 0), datetime(2026, 12, 7, 11, 0))]  # 11-13 Cairo
    assert next_free_slot_minutes(slots, NOW, off) == 180


def test_scrum_352_time_off_covering_everything_means_no_next_slot() -> None:
    off = [(NOW, NOW.replace(year=2028))]
    assert next_free_slot_minutes([WeeklySlot(0, time(12), time(13))], NOW, off) is None


def test_scrum_352_lawyer_on_leave_ranks_after_an_available_one() -> None:
    soon = [WeeklySlot(0, time(12), time(14))]
    later = [WeeklySlot(2, time(9), time(12))]
    on_leave = Candidate(
        id=_id(1),
        niches=("labor",),
        fee_min=300,
        fee_max=600,
        years_experience=5,
        city="القاهرة",
        rating=4.5,
        slots=tuple(soon),
        blocks=((NOW, NOW.replace(day=20)),),
    )
    result = match_lawyers(
        [on_leave, lawyer(2, rating=4.5, slots=later)], Criteria("labor", None), now=NOW
    )
    assert ids(result) == [2, 1]


def test_scrum_352_no_slots_means_no_next_slot() -> None:
    assert next_free_slot_minutes([], NOW) is None
