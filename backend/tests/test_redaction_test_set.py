"""SCRUM-535: the annotated redaction test set is well formed.

Each line of backend/data/eval/redaction_test_set.jsonl is one invented text
(a chat question, an intake message or a case note) with every identifier in
it marked by type and position. SCRUM-536 measures the detector against these
marks; this file only checks that the marks are correct and the data is safe
to keep in a public repository. The rules are in docs/redaction-test-set.md.
"""

import json
import pathlib
import re
from collections import Counter
from datetime import date

import pytest
from services.llm.redaction.labels import EntityType
from services.llm.redaction.normalize import to_ascii_digits

SET_PATH = (
    pathlib.Path(__file__).resolve().parents[1]
    / "data"
    / "eval"
    / "redaction_test_set.jsonl"
)

# The detector's types, plus two the story SCRUM-481 asks for but the
# detector does not support yet (covered in PR #598). SCRUM-536 reports those as gaps.
NOT_YET_DETECTED = {"case_number", "iban"}
ALLOWED_TYPES = {entity.value for entity in EntityType} | NOT_YET_DETECTED
KINDS = {"chat_question", "intake_message", "case_note"}
REGISTERS = {"formal", "colloquial", "mixed"}
TEST_EMAIL_DOMAINS = {"example.com", "example.org", "example.net"}


def load_set() -> list[dict]:
    with open(SET_PATH, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


CASES = load_set()


def all_spans() -> list[tuple[str, dict]]:
    return [(case["id"], span) for case in CASES for span in case["spans"]]


def test_scrum_535_ids_are_unique_and_numbered() -> None:
    ids = [case["id"] for case in CASES]
    assert len(ids) == len(set(ids))
    assert all(re.fullmatch(r"RT-\d{3}", case_id) for case_id in ids)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_scrum_535_case_fields(case: dict) -> None:
    assert set(case) == {"id", "kind", "register", "text", "spans", "note"}
    assert case["kind"] in KINDS
    assert case["register"] in REGISTERS
    assert case["text"].strip()
    assert case["note"].strip()


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_scrum_535_spans_match_the_text(case: dict) -> None:
    previous_end = 0
    for span in case["spans"]:
        assert set(span) == {"type", "start", "end", "text"}
        assert span["type"] in ALLOWED_TYPES
        assert 0 <= span["start"] < span["end"] <= len(case["text"])
        assert case["text"][span["start"] : span["end"]] == span["text"]
        assert span["text"] == span["text"].strip()
        assert span["start"] >= previous_end, "spans overlap or are out of order"
        previous_end = span["end"]


def test_scrum_535_every_type_has_examples() -> None:
    counts = Counter(span["type"] for _, span in all_spans())
    assert set(counts) == ALLOWED_TYPES
    assert min(counts.values()) >= 4


def test_scrum_535_has_texts_with_no_identifiers() -> None:
    negatives = [case for case in CASES if not case["spans"]]
    assert len(negatives) >= 15


def test_scrum_535_covers_formal_and_colloquial_text() -> None:
    registers = Counter(case["register"] for case in CASES)
    assert registers["formal"] >= 15
    assert registers["colloquial"] >= 15


def test_scrum_535_emails_use_reserved_test_domains() -> None:
    for case_id, span in all_spans():
        if span["type"] == "email":
            domain = span["text"].rsplit("@", 1)[1].lower()
            assert domain in TEST_EMAIL_DOMAINS, case_id
    for case in CASES:
        for domain in re.findall(r"@([A-Za-z0-9.-]+)", case["text"]):
            assert domain.rstrip(".").lower() in TEST_EMAIL_DOMAINS, case["id"]


def test_scrum_535_national_ids_have_a_valid_format() -> None:
    """14 digits: century, birth date, governorate code, then 5 digits."""
    for case_id, span in all_spans():
        if span["type"] != "national_id":
            continue
        digits = to_ascii_digits(span["text"])
        assert re.fullmatch(r"[23]\d{13}", digits), case_id
        century = 1900 if digits[0] == "2" else 2000
        date(century + int(digits[1:3]), int(digits[3:5]), int(digits[5:7]))
        governorate = int(digits[7:9])
        assert 1 <= governorate <= 35 or governorate == 88, case_id


def test_scrum_535_ibans_are_egyptian_format() -> None:
    for case_id, span in all_spans():
        if span["type"] == "iban":
            assert re.fullmatch(r"EG\d{27}", span["text"]), case_id
