"""Intake test set: 15 sample conversations checked by the summary validator.

Each line of backend/data/eval/intake_test_set.jsonl is one conversation, the
summary the lawyer would see, and the (field, issue) flags the validator must
raise. The validator must raise exactly those flags, and must not change the
intake (unknown values stay "not_provided" or "missing").
"""

import json
import pathlib

import pytest
from services.intake.agent import new_intake_state
from services.intake.case_summary import client_messages
from services.intake.validation import validate_summary

SET_PATH = (
    pathlib.Path(__file__).resolve().parents[1]
    / "data"
    / "eval"
    / "intake_test_set.jsonl"
)


def load_set() -> list[dict]:
    with open(SET_PATH, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def build_intake(case: dict) -> dict:
    data = new_intake_state()
    data["turns"] = case["turns"]
    for key, entry in case["fields"].items():
        data["fields"][key] = dict(entry)
    data["case_summary"] = {
        "version": "intake-summary-v1",
        "source": "generated",
        "overview": case.get("overview"),
        "evidence": case.get("evidence", {}),
        "cited_articles": [],
        "client_edited": case.get("client_edited", []),
        "overrides": [],
    }
    return data


CASES = load_set()


def test_set_has_15_conversations():
    assert len(CASES) == 15
    assert len({c["id"] for c in CASES}) == 15


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_validator_raises_expected_flags(case: dict) -> None:
    intake = build_intake(case)
    before = json.dumps(intake, sort_keys=True, ensure_ascii=False)

    result = validate_summary(intake, client_messages(intake, case["legal_chat"]))

    got = sorted(
        (field, flag["issue"])
        for field, flags in result["flags"].items()
        for flag in flags
    )
    want = sorted((e["field"], e["issue"]) for e in case["expected_flags"])
    assert got == want, case["scenario"]

    # Validation only reports; unknowns keep their status and nothing is changed.
    assert json.dumps(intake, sort_keys=True, ensure_ascii=False) == before
    for key, entry in case["fields"].items():
        if entry["status"] != "provided":
            assert intake["fields"][key]["status"] == entry["status"]
