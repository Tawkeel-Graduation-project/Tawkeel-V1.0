"""SCRUM-510: the Civil Code (Law 131/1948) file and its retrieval questions.

None of the questions is lawyer-checked yet.
"""

from __future__ import annotations

import json
from pathlib import Path

from services.rag.citations import make_excerpt

from scripts.load_corpus import NOT_SEARCHABLE, read_corpus

DATA = Path(__file__).resolve().parents[1] / "data"
CIVIL = DATA / "laws" / "civil-131-1948.jsonl"
QUESTIONS = DATA / "eval" / "retrieval_eval_set_civil.jsonl"
LAW = "القانون المدني رقم 131 لسنة 1948"
# Repealed blocks; the first article of each carries the notice for the block.
REPEALED = [range(54, 81), range(389, 418), range(747, 772)]


def load(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def code() -> dict[str, dict]:
    records = [r for r in load(CIVIL) if r["part"] == "code"]
    by_id = {r["article_id"]: r for r in records}
    assert len(by_id) == len(records)
    return by_id


def test_every_article_number_has_one_record() -> None:
    assert len(load(CIVIL)) == 1151
    assert set(code()) == {str(n) for n in range(1, 1150)}


def test_only_one_notice_per_repealed_block_is_loaded() -> None:
    articles = read_corpus(CIVIL)
    body = [a.article_number for a in articles if a.source_name == LAW]
    hidden = {str(n) for block in REPEALED for n in block[1:]}
    assert len(articles) == 1073
    assert len(body) == len(set(body))
    assert set(body) == {str(n) for n in range(1, 1150)} - hidden
    assert all(a.text.strip() for a in articles)


def test_civil_records_do_not_claim_to_be_the_gazette_text() -> None:
    for record in load(CIVIL):
        assert record["status"] != "as_published"
        assert "WIPO" in record["source"]


def test_amended_articles_carry_their_note_in_the_text() -> None:
    by_id = code()
    for article, part in (("377", "(2)"), ("502", "(هـ)"), ("874", "(3)")):
        note = by_id[article]["text"].partition("(ملاحظة:")[2]
        assert part in note, article  # the note names the paragraph it is about
        assert "المصدر:" in note, article
        assert ";" in by_id[article]["source"], article  # where the change was read
    for article in ("377", "874"):  # changes read on a website only say so
        assert "الجريدة الرسمية" in by_id[article]["text"].partition("المصدر:")[2]
        assert "not checked on the Gazette" in by_id[article]["source"]


def test_a_late_note_is_also_said_at_the_start() -> None:
    # The citation card shows only the first 300 characters of the text.
    texts = {
        a.article_number: a.text for a in read_corpus(CIVIL) if a.source_name == LAW
    }
    card = {n: make_excerpt(texts[n]) for n in ("377", "502")}
    assert "خمس سنوات بدلا من ثلاث بالقانون رقم 646 لسنة 1953" in card["377"]
    assert "لا يمنع الأب أو الأم من الرجوع في الهبة للولد" in card["502"]
    for number, text in texts.items():
        if "(ملاحظة:" in text:
            assert "(ملاحظة:" in make_excerpt(text), number


def test_502_still_bars_revoking_a_gift_to_a_close_relative() -> None:
    # SCC case 97/30 lifts the bar only for a parent's gift to a child.
    text = code()["502"]["text"]
    assert "\n(هـ) إذا كانت الهبة لذي رحم محرم." in text
    assert "هبة أي من الوالدين لولده" in text.partition("(ملاحظة:")[2]


def test_lookalike_words_that_change_the_rule() -> None:
    by_id = code()
    for article, right, wrong in (
        ("140", "نقص الأهلية", "نقض الأهلية"),
        ("528", "حجر عليه", "حجز عليه"),
        ("773", "من الجائز إثبات", "الحائز"),
        ("891", "نوزع فيها", "توزع فيها"),
    ):
        assert right in by_id[article]["text"], article
        assert wrong not in by_id[article]["text"], article


def test_repealed_articles_say_so() -> None:
    by_id = code()
    repealed = {a for a, r in by_id.items() if "repealed" in r["flags"]}
    assert repealed == {str(n) for block in REPEALED for n in block}
    for a in repealed:
        assert f"المادة {a} من القانون المدني ملغاة" in by_id[a]["text"]
    for block in REPEALED:
        first = by_id[str(block[0])]
        assert NOT_SEARCHABLE not in first["flags"]
        assert f"من {block[0]} إلى {block[-1]}" in first["text"]
        # The loader drops ``source``, so the notice itself says it is unverified.
        note = first["text"].split("\n")[-1]
        assert note.startswith("(ملاحظة:") and note.endswith(")")
        assert "الجريدة الرسمية" in note and "المصدر:" in note


def test_every_gold_article_exists_in_the_civil_code() -> None:
    stored = {a.article_number for a in read_corpus(CIVIL) if a.source_name == LAW}
    questions = load(QUESTIONS)
    assert len(questions) == 26
    assert len({q["id"] for q in questions}) == len(questions)
    for q in questions:
        assert q["law"] == LAW, q["id"]
        assert set(q["relevant_articles"]) <= stored, q["id"]
        assert q["lawyer_verified"] is False
