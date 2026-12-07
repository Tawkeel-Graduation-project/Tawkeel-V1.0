"""The lawyer interview kit matches the intake fields and niches (SCRUM-420).

The kit (docs/SCRUM-420-lawyer-interview-kit.md) asks lawyers about every
field the intake collects and every niche it classifies into. If a field or
niche is added, renamed or removed, this fails until the kit is updated, so
the interviews never check an outdated list.
"""

import re
from pathlib import Path

import pytest
from services.intake.fields import (
    ALL_FIELDS,
    FIELD_LABELS,
    REQUIRED_FIELDS,
    TEMPLATE_QUESTIONS,
)
from services.intake.niches import NICHE_LABELS, SELECTABLE_NICHES, Niche, parse_niche

KIT = Path(__file__).resolve().parents[2] / "docs" / "SCRUM-420-lawyer-interview-kit.md"


@pytest.fixture(scope="module")
def kit() -> str:
    return KIT.read_text(encoding="utf-8")


def _table_rows(kit: str, key: str) -> dict[str, list[str]]:
    """Table rows of the kit by their backticked key: {key: cells}."""
    rows = {}
    for line in kit.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        for cell in cells:
            if re.fullmatch(r"`[a-z_]+`", cell) and cell.strip("`") == key:
                rows[key] = cells
    return rows


@pytest.mark.parametrize("field", ALL_FIELDS, ids=lambda f: f.value)
def test_every_intake_field_is_in_the_kit(kit: str, field) -> None:
    row = _table_rows(kit, field.value).get(field.value)
    assert row, f"{field.value} is missing from the interview kit"
    assert FIELD_LABELS[field] in row
    assert ("أساسي" if field in REQUIRED_FIELDS else "اختياري") in row


@pytest.mark.parametrize("field", list(TEMPLATE_QUESTIONS), ids=lambda f: f.value)
def test_kit_shows_the_question_the_client_is_asked(kit: str, field) -> None:
    # The kit may shorten a question, but its first sentence must match.
    first = re.split(r"[؟?]", TEMPLATE_QUESTIONS[field])[0].strip()
    assert first in kit, f"the kit's question for {field.value} is out of date"


@pytest.mark.parametrize("niche", SELECTABLE_NICHES, ids=lambda n: n.value)
def test_every_niche_is_in_the_kit(kit: str, niche: Niche) -> None:
    row = _table_rows(kit, niche.value).get(niche.value)
    assert row, f"{niche.value} is missing from the interview kit"
    assert NICHE_LABELS[niche] in row


def test_classification_stories_expect_real_niches(kit: str) -> None:
    stories = re.findall(r"^\| (CS-\d+) \| «.+?» \| (.+?) \|$", kit, re.MULTILINE)
    assert len(stories) >= len(SELECTABLE_NICHES)
    covered = set()
    for story_id, expected in stories:
        if expected.startswith("غير واضح"):
            continue
        niche = parse_niche(expected)
        assert niche is not None, f"{story_id}: unknown niche «{expected}»"
        covered.add(niche)
    # Every niche has at least one story the lawyers classify.
    assert covered == set(SELECTABLE_NICHES)
