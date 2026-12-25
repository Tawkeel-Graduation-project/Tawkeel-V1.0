"""SCRUM-574: the follow-up test conversations are well formed.

Each line of backend/data/eval/followup_test_set.jsonl is one short chat: the
earlier turns, a follow-up question, whether it should be treated as a
follow-up, a reference standalone question, and the Law 14/2025 article(s)
that answer it. The set is used to compare retrieval with and without the
follow-up rewrite (SCRUM-573). See docs/followup-test-set.md.
"""

import json
import pathlib

import pytest

DATA = pathlib.Path(__file__).resolve().parents[1] / "data"
SET_PATH = DATA / "eval" / "followup_test_set.jsonl"
LAW_PATH = DATA / "laws" / "labor-14-2025.jsonl"
CATEGORIES = {"ellipsis", "condition", "chained", "topic_shift", "standalone"}


def load(path: pathlib.Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


CASES = load(SET_PATH)
LAW_ARTICLES = {(r["part"], r["article_id"]) for r in load(LAW_PATH)}


def test_scrum_574_ids_are_unique() -> None:
    ids = [case["id"] for case in CASES]
    assert len(ids) == len(set(ids)) == len(CASES)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_scrum_574_case_fields(case: dict) -> None:
    assert set(case) == {
        "id",
        "category",
        "turns",
        "followup",
        "expected_followup",
        "standalone",
        "gold",
        "lawyer_verified",
        "note",
    }
    assert case["category"] in CATEGORIES
    assert isinstance(case["expected_followup"], bool)
    assert case["followup"].strip() and case["standalone"].strip()
    assert isinstance(case["lawyer_verified"], bool)
    assert case["expected_followup"] == (case["category"] != "standalone")
    if case["category"] == "chained":
        assert len(case["turns"]) >= 4, "a chained case needs an earlier follow-up"


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_scrum_574_turns_alternate_and_end_with_an_answer(case: dict) -> None:
    senders = [turn["sender"] for turn in case["turns"]]
    assert senders, "a follow-up needs an earlier question"
    assert senders == ["user", "assistant"] * (len(senders) // 2)
    assert all(turn["content"].strip() for turn in case["turns"])


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_scrum_574_gold_articles_exist_in_law_14_2025(case: dict) -> None:
    assert case["gold"]
    for gold in case["gold"]:
        assert (gold["part"], gold["article"]) in LAW_ARTICLES


def test_scrum_574_standalone_questions_are_left_as_they_are() -> None:
    for case in CASES:
        if not case["expected_followup"]:
            assert case["standalone"] == case["followup"], case["id"]


def test_scrum_574_has_both_kinds() -> None:
    kinds = {case["expected_followup"] for case in CASES}
    assert kinds == {True, False}
    assert any(case["category"] == "chained" for case in CASES)
