"""SCRUM-510: the personal status law files and their retrieval questions.

None of the questions is lawyer-checked yet.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.eval_retrieval import calculate_hit_at_k, normalize_article_number
from scripts.load_corpus import read_corpus

DATA = Path(__file__).resolve().parents[1] / "data"
QUESTIONS = DATA / "eval" / "retrieval_eval_set_personal_status.jsonl"
COUNTS = {"25-1920": 14, "25-1929": 32, "77-1943": 51, "1-2000": 86, "10-2004": 20}


def path(law: str) -> Path:
    return DATA / "laws" / f"personal-status-{law}.jsonl"


def load(file: Path) -> list[dict]:
    with open(file, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


@pytest.mark.parametrize(("law", "count"), COUNTS.items())
def test_each_law_loads_with_unique_articles(law: str, count: int) -> None:
    articles = list(read_corpus(path(law)))
    assert len(articles) == count
    assert len({(a.source_name, a.article_number) for a in articles}) == count
    number, year = law.split("-")
    assert all(f"رقم {number} لسنة {year}" in a.source_name for a in articles)
    # The number is stored apart, for «مكررا» articles too.
    assert not [a.article_number for a in articles if a.text.startswith("مادة (")]


def test_changed_articles_carry_their_note_in_the_text() -> None:
    for law in COUNTS:
        for r in load(path(law)):
            marked = {"amended", "repealed", "scc_ruling"} & set(r["flags"])
            assert ("(ملاحظة:" in r["text"]) or not marked, r["id"]
            if "repealed" in r["flags"]:
                assert "ملغاة" in r["text"], r["id"]


def test_court_rulings_are_noted() -> None:
    ruled = {
        r["id"]: r["text"]
        for law in COUNTS
        for r in load(path(law))
        if "scc_ruling" in r["flags"]
    }
    assert set(ruled) == {
        "personal-status-25-1929-code-18-bis-3",
        "personal-status-25-1929-code-20",
        "personal-status-1-2000-code-21",
    }
    assert all("المحكمة الدستورية العليا" in text for text in ruled.values())


def test_every_gold_article_exists_in_its_law() -> None:
    stored = {
        (a.source_name, a.article_number)
        for law in COUNTS
        for a in read_corpus(path(law))
    }
    questions = load(QUESTIONS)
    assert len(questions) == 26
    assert len({q["id"] for q in questions}) == len(questions)
    for q in questions:
        for article in q["relevant_articles"]:
            assert (q["law"], article) in stored, q["id"]
        assert q["lawyer_verified"] is False


def test_a_bis_article_is_not_scored_as_its_base_article() -> None:
    assert normalize_article_number("18") == "18"
    forms = {
        normalize_article_number(a)
        for a in ("18", "18 مكررا", "18 مكررا ثانيا", "18 مكررا ثالثا")
    }
    assert len(forms) == 4
    assert normalize_article_number("المادة ١٨ مكرر") == "18 مكرر"
    assert not calculate_hit_at_k(["18", "18 مكررا"], ["18 مكررا ثانيا"], 5)
