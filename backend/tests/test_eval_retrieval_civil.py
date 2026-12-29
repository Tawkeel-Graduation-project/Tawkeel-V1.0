"""SCRUM-510: the Civil Code (Law 131/1948) file and its retrieval questions.

None of the questions is lawyer-checked yet.
"""

from __future__ import annotations

import json
from pathlib import Path

from scripts.load_corpus import read_corpus

DATA = Path(__file__).resolve().parents[1] / "data"
CIVIL = DATA / "laws" / "civil-131-1948.jsonl"
QUESTIONS = DATA / "eval" / "retrieval_eval_set_civil.jsonl"
LAW = "القانون المدني رقم 131 لسنة 1948"


def load(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def test_civil_code_loads_with_one_source_and_unique_articles() -> None:
    articles = list(read_corpus(CIVIL))
    body = [a for a in articles if a.source_name == LAW]
    assert len(articles) == 1151
    # One record per article, repealed ones too: the citation check matches one number.
    assert {a.article_number for a in body} == {str(n) for n in range(1, 1150)}
    assert len({a.article_number for a in body}) == len(body)
    assert all(a.text.strip() for a in articles)


def test_civil_records_do_not_claim_to_be_the_gazette_text() -> None:
    for record in load(CIVIL):
        assert record["status"] != "as_published"
        assert "WIPO" in record["source"]


def test_amended_articles_carry_their_note_in_the_text() -> None:
    by_id = {r["article_id"]: r for r in load(CIVIL) if r["part"] == "code"}
    for article, part in (("377", "(2)"), ("502", "(هـ)"), ("874", "(3)")):
        note = by_id[article]["text"].partition("(ملاحظة:")[2]
        assert part in note, article  # the note names the paragraph it is about


def test_repealed_articles_say_so() -> None:
    repealed = [r for r in load(CIVIL) if "repealed" in r["flags"]]
    assert len(repealed) == 56
    for r in repealed:
        assert f"المادة {r['article_id']} من القانون المدني ملغاة" in r["text"]


def test_every_gold_article_exists_in_the_civil_code() -> None:
    stored = {a.article_number for a in read_corpus(CIVIL) if a.source_name == LAW}
    questions = load(QUESTIONS)
    assert len(questions) == 22
    assert len({q["id"] for q in questions}) == len(questions)
    for q in questions:
        assert q["law"] == LAW, q["id"]
        assert set(q["relevant_articles"]) <= stored, q["id"]
        assert q["lawyer_verified"] is False
