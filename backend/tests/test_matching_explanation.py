"""The "why suggested" line (SCRUM-353, PRD C7, story SCRUM-255).

Acceptance criterion (SCRUM-255): explanations use only profile data. Decided
on SCRUM-353: a fixed Arabic template, no LLM; a missing field is left out,
never guessed; no client text goes into it.
"""

import uuid

import pytest
from services.matching.explanation import explain, years_text
from services.matching.rules import Candidate, Match


def match(
    niche_match=True,
    within_budget=True,
    nearest=False,
    **profile,
) -> Match:
    fields = {
        "niches": ("labor",),
        "fee_min": 300,
        "fee_max": 600,
        "years_experience": 8,
        "city": "القاهرة",
        "rating": 4.5,
    } | profile
    candidate = Candidate(id=uuid.uuid4(), slots=(), **fields)
    return Match(
        candidate=candidate,
        niche_match=niche_match,
        within_budget=within_budget,
        nearest=nearest,
        next_slot_minutes=None,
    )


def test_scrum_353_full_profile() -> None:
    assert explain(match(), niche="labor") == (
        "تخصص عمل وعمال، الأتعاب 300–600 ج.م وتبدأ في حدود ميزانيتك، "
        "خبرة 8 سنوات، التقييم 4.5 من 5، في القاهرة"
    )


def test_scrum_353_nearest_match_says_so() -> None:
    line = explain(match(within_budget=False, nearest=True), niche="labor")
    assert "الأتعاب 300–600 ج.م (الأقرب لميزانيتك)" in line
    assert "حدود ميزانيتك" not in line


def test_scrum_353_unknown_budget_shows_fees_without_a_claim() -> None:
    line = explain(match(within_budget=None), niche="labor")
    assert "الأتعاب 300–600 ج.م،" in line
    assert "ميزانيتك" not in line


def test_scrum_353_missing_fields_are_left_out_not_guessed() -> None:
    line = explain(
        match(
            fee_min=None, fee_max=None, years_experience=None, rating=None, city=None
        ),
        niche="labor",
    )
    assert line == "تخصص عمل وعمال"


def test_scrum_353_no_niche_claim_when_the_niche_did_not_match() -> None:
    line = explain(match(niche_match=False), niche=None)
    assert "متخصص" not in line


def test_scrum_353_one_sided_fee_range() -> None:
    assert "الأتعاب من 300 ج.م" in explain(match(fee_max=None), niche="labor")
    assert "الأتعاب حتى 600 ج.م" in explain(match(fee_min=None), niche="labor")


def test_scrum_353_nothing_to_say_has_a_plain_fallback() -> None:
    line = explain(
        match(
            niche_match=False,
            within_budget=None,
            fee_min=None,
            fee_max=None,
            years_experience=None,
            rating=None,
            city=None,
        ),
        niche=None,
    )
    assert line == "حساب موثَّق على المنصة"


def test_scrum_353_uses_only_profile_fields() -> None:
    """Only the lawyer's own data appears: the city is the lawyer's, and
    nothing about the client (budget amount, facts) is in the line."""
    line = explain(match(city="طنطا"), niche="labor")
    assert "طنطا" in line
    for client_value in ("5000", "حوالي", "فصلني"):
        assert client_value not in line


@pytest.mark.parametrize(
    ("years", "text"),
    [
        (1, "خبرة سنة واحدة"),
        (2, "خبرة سنتين"),
        (3, "خبرة 3 سنوات"),
        (10, "خبرة 10 سنوات"),
        (11, "خبرة 11 سنة"),
        (25, "خبرة 25 سنة"),
    ],
)
def test_scrum_353_years_use_arabic_number_agreement(years, text) -> None:
    assert years_text(years) == text


def test_scrum_353_zero_years_is_left_out() -> None:
    assert years_text(0) is None


@pytest.mark.parametrize(
    "profile",
    [
        {},
        {"fee_max": None},
        {"fee_min": None},
        {"rating": None, "city": None},
    ],
)
def test_scrum_353_wording_fits_any_lawyer(profile) -> None:
    """Review fix: no masculine-only words; the profile has no gender field."""
    for flags in ({}, {"nearest": True}, {"within_budget": False}):
        line = explain(match(**flags, **profile), niche="labor")
        for word in ("متخصص", "أتعابه", "تقييمه", "خبرته", "محامٍ"):
            assert word not in line
    assert "محامٍ" not in explain(
        match(
            niche_match=False,
            fee_min=None,
            fee_max=None,
            years_experience=None,
            rating=None,
            city=None,
        ),
        niche=None,
    )
