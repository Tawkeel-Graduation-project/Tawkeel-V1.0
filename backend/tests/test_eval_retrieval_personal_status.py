"""SCRUM-510: the personal status law files and their retrieval questions.

None of the questions is lawyer-checked yet.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from services.rag.citations import article_key, mentioned_articles
from services.rag.fast import focus_text
from services.rag.notes import law_text_and_notes, split_notes

from scripts.eval_retrieval import (
    answer_in_prompt,
    calculate_hit_at_k,
    normalize_article_number,
)
from scripts.load_corpus import Article, read_corpus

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
    assert len(questions) == 27
    assert len({q["id"] for q in questions}) == len(questions)
    for q in questions:
        for article in q["relevant_articles"]:
            assert (q["law"], article) in stored, q["id"]
        assert q["lawyer_verified"] is False


# --- What reaches the chat (review of #605) --------------------------------------

SOURCE_CHARS = 1000  # RAG_CHAT_SOURCE_CHARS


def stored_articles() -> list[Article]:
    """Every article of ``data/laws``, as the database stores it."""
    return [a for f in sorted((DATA / "laws").glob("*.jsonl")) for a in read_corpus(f)]


def test_every_note_reaches_the_prompt_and_the_card_whole() -> None:
    noted = 0
    for article in stored_articles():
        _, notes = split_notes(article.text)
        assert article.text.count("(ملاحظة:") == len(notes), article
        noted += bool(notes)
        prompt = focus_text(article.text, "سؤال", SOURCE_CHARS)
        quoted, shown = law_text_and_notes(article.text)
        assert "ملاحظة:" not in quoted, article
        for note in notes:
            assert note in prompt, article
            assert note == f"(ملاحظة: {shown[notes.index(note) - len(notes)]})", article
    assert noted == 43


def test_the_answer_of_each_question_survives_the_shortening() -> None:
    texts = {
        (a.source_name, a.article_number): a.text
        for law in COUNTS
        for a in read_corpus(path(law))
    }
    for q in load(QUESTIONS):
        articles = [texts[q["law"], n] for n in q["relevant_articles"]]
        assert any(
            q["answer_text"] in focus_text(t, q["question"], SOURCE_CHARS)
            for t in articles
        ), q["id"]


def test_the_struck_down_limit_is_never_shown_alone() -> None:
    article = next(a for a in read_corpus(path("25-1929")) if a.article_number == "20")
    question = "لحد سن كام الأولاد يفضلوا في حضانة أمهم"  # ret-ps01
    prompt = focus_text(article.text, question, SOURCE_CHARS)
    assert "عند عدم وجود الأبوين" in prompt
    assert "37 لسنة 33 قضائية" in prompt
    quoted, notes = law_text_and_notes(article.text)
    assert "37 لسنة 33 قضائية" in " ".join(notes)
    assert "37 لسنة 33 قضائية" not in quoted


def test_repealed_articles_have_no_law_text_to_quote() -> None:
    empty = {
        (law, a.article_number)
        for law in ("personal-status-25-1920", "civil-131-1948")
        for a in read_corpus(DATA / "laws" / f"{law}.jsonl")
        if not law_text_and_notes(a.text)[0]
    }
    assert empty == {
        *(("personal-status-25-1920", n) for n in ("3", "7", "12")),
        *(("civil-131-1948", n) for n in ("54", "389", "747")),
    }
    others = [a for a in stored_articles() if not law_text_and_notes(a.text)[0]]
    assert len(others) == len(empty)


def test_articles_naming_the_old_court_point_to_the_family_court() -> None:
    noted = {
        r["id"].removeprefix("personal-status-")
        for law in COUNTS
        for r in load(path(law))
        if "see_law_10_2004" in r["flags"]
    }
    assert noted == {
        "25-1929-code-11-bis-2",
        "1-2000-promulgation-1",
        *(f"1-2000-code-{n}" for n in (3, 6, 9, 10, 11, 24, 33, 56, 62, 63)),
    }
    # «هذا القانون» would be the wrong law inside 25/1929.
    obedience = next(
        r for r in load(path("25-1929")) if r["article_id"] == "11 مكررا ثانيا"
    )
    assert "طبقا للقانون رقم 1 لسنة 2000" in obedience["text"]


def test_eval_and_citation_check_name_bis_articles_the_same_way() -> None:
    for article in stored_articles():
        number = article.article_number
        assert mentioned_articles(f"المادة {number}") == {
            normalize_article_number(number)
        }, number


def test_answer_in_prompt_reads_only_the_right_article() -> None:
    def ask(number: str, answer: str) -> bool:
        chunk = SimpleNamespace(source_name="قانون س", article_number=number, text="نص")
        return answer_in_prompt([(chunk, 0.1)], ["5"], "قانون س", "؟", answer, 1000)

    assert ask("5", "نص")
    assert not ask("5", "غيره")
    assert not ask("6", "نص")


def test_a_bis_article_is_not_scored_as_its_base_article() -> None:
    assert normalize_article_number("18") == "18"
    forms = {
        normalize_article_number(a)
        for a in ("18", "18 مكررا", "18 مكررا ثانيا", "18 مكررا ثالثا")
    }
    assert len(forms) == 4
    assert normalize_article_number("المادة ١٨ مكرر") == "18 مكرر"
    assert not calculate_hit_at_k(["18", "18 مكررا"], ["18 مكررا ثانيا"], 5)


def test_scoring_and_the_citation_check_read_numbers_the_same_way() -> None:
    for spelling in ("18 مكررا ثالثا", "18 مكرر (ثالثا)", "المادة ١٨ مكرر 3"):
        assert normalize_article_number(spelling) == "18 مكرر ثالث"
        assert article_key(spelling) == "18 مكرر ثالث"
    assert normalize_article_number("18 مكررا (أ)") == "18 مكرر أ"
    assert normalize_article_number("issuing:1") == "issuing:1"
