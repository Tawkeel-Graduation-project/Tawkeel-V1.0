"""SCRUM-582: the corpus loader reads the Official Gazette records in data/laws/.

Labour Law 14/2025 must load article by article, with its 13 issuing articles
kept apart from body articles 1-298 (they share numbers), and without the
heading line each record starts with. Law 12/2003 must still load as before.
"""

import json
import re
from collections import Counter
from pathlib import Path

import pytest

from scripts.load_corpus import ISSUING_SUFFIX, gazette_article, read_corpus

LAWS = Path(__file__).resolve().parents[1] / "data" / "laws"
LABOUR_2025 = "قانون العمل رقم 14 لسنة 2025"
HEADING = re.compile(r"^\(?\s*(?:ال)?مادة\b")


def record(**overrides) -> dict:
    base = {
        "id": "labor-14-2025-code-8",
        "law": "labor",
        "law_name_ar": "قانون العمل",
        "law_number": "14/2025",
        "part": "code",
        "article_id": "8",
        "text": "مادة (٨) :\nيكون للمبالغ المستحقة للعامل امتياز.",
        "flags": [],
    }
    return base | overrides


def test_scrum_582_body_article() -> None:
    article = gazette_article(record())
    assert article.source_name == LABOUR_2025
    assert article.article_number == "8"
    assert article.text == "يكون للمبالغ المستحقة للعامل امتياز."


def test_scrum_582_issuing_article_has_its_own_source() -> None:
    article = gazette_article(
        record(
            part="promulgation",
            article_id="1",
            text="( المادة الأولى )\nيُعمل بأحكام القانون المرافق.",
        )
    )
    assert article.source_name == LABOUR_2025 + ISSUING_SUFFIX
    assert article.article_number == "1"
    assert article.text == "يُعمل بأحكام القانون المرافق."


def test_scrum_582_text_without_a_heading_is_kept_whole() -> None:
    text = "يُعمل بأحكام القانون المرافق.\nسطر ثان."
    assert gazette_article(record(text=text)).text == text


def test_scrum_582_a_first_line_that_starts_with_madda_is_not_a_heading() -> None:
    text = "مادة التعويض تُحسب على أساس الأجر.\nسطر ثان."
    assert gazette_article(record(text=text)).text == text


def test_scrum_582_unknown_part_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown part"):
        gazette_article(record(part="annex"))


def test_scrum_582_labour_law_2025_file() -> None:
    articles = read_corpus(LAWS / "labor-14-2025.jsonl")
    assert len(articles) == 311
    keys = Counter((a.source_name, a.article_number) for a in articles)
    assert max(keys.values()) == 1, "two articles share a source and number"
    issuing = [a for a in articles if a.source_name.endswith(ISSUING_SUFFIX)]
    body = [a for a in articles if a.source_name == LABOUR_2025]
    assert sorted(int(a.article_number) for a in issuing) == list(range(1, 14))
    assert sorted(int(a.article_number) for a in body) == list(range(1, 299))
    assert not [a.article_number for a in articles if HEADING.match(a.text)]
    assert all(a.text for a in articles)


@pytest.mark.parametrize(
    ("file_name", "law", "count"),
    [
        (
            "personal-data-151-2020.jsonl",
            "قانون حماية البيانات الشخصية رقم 151 لسنة 2020",
            56,
        ),
        ("consumer-181-2018.jsonl", "قانون حماية المستهلك رقم 181 لسنة 2018", 81),
    ],
)
def test_scrum_582_other_gazette_files_parse(
    file_name: str, law: str, count: int
) -> None:
    articles = read_corpus(LAWS / file_name)
    assert len(articles) == count
    assert {a.source_name for a in articles} == {law, law + ISSUING_SUFFIX}
    assert not [a.article_number for a in articles if HEADING.match(a.text)]


def test_scrum_582_record_ids_match_the_parts() -> None:
    """Noura's condition: issuing and body articles have separate record ids."""
    with open(LAWS / "labor-14-2025.jsonl", encoding="utf-8") as f:
        records = [json.loads(line) for line in f if line.strip()]
    for r in records:
        assert r["id"] == f"labor-14-2025-{r['part']}-{r['article_id']}"


def test_scrum_582_law_12_2003_still_loads_the_same() -> None:
    articles = read_corpus(
        Path(__file__).resolve().parents[1] / "data" / "labor_law.jsonl"
    )
    assert len(articles) == 208
    assert all("12 لسنة 2003" in a.source_name for a in articles)
