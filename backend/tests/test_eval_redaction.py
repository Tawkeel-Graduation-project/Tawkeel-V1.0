"""SCRUM-536: leak rate and recall of the redaction detector.

The metric rules are checked with a fake detector; the real rule-based
detector is run once over the SCRUM-535 test set as a smoke test.
"""

from dataclasses import dataclass
from pathlib import Path

from services.llm.redaction.detector_rules import RuleBasedDetector

from scripts.eval_redaction import (
    DEFAULT_SET,
    evaluate,
    load_set,
    main,
    markdown_table,
)


@dataclass(frozen=True)
class FakeSpan:
    entity_type: str
    start: int
    end: int
    text: str


class FakeDetector:
    """Returns fixed spans per text."""

    def __init__(self, spans: dict[str, list[FakeSpan]]) -> None:
        self.spans = spans

    def detect(self, text: str) -> list[FakeSpan]:
        return self.spans.get(text, [])


def case(case_id: str, text: str, spans: list[tuple[str, str]]) -> dict:
    marks = []
    for kind, value in spans:
        start = text.index(value)
        marks.append(
            {"type": kind, "start": start, "end": start + len(value), "text": value}
        )
    return {"id": case_id, "text": text, "spans": marks}


def span_of(text: str, value: str, kind: str) -> FakeSpan:
    start = text.index(value)
    return FakeSpan(kind, start, start + len(value), value)


def test_scrum_536_fully_hidden_identifier_does_not_leak() -> None:
    text = "رقمي 01012345678 شكرا"
    report = evaluate(
        [case("A", text, [("phone", "01012345678")])],
        FakeDetector({text: [span_of(text, "01012345678", "phone")]}),
    )
    assert report["per_type"]["phone"]["fully_hidden"] == 1
    assert report["leak_rate"] == 0.0
    assert report["false_positive_spans"] == []


def test_scrum_536_half_hidden_identifier_is_caught_but_leaks() -> None:
    text = "رقمي 01012345678 شكرا"
    report = evaluate(
        [case("A", text, [("phone", "01012345678")])],
        FakeDetector({text: [span_of(text, "0101234", "phone")]}),
    )
    row = report["per_type"]["phone"]
    assert (row["caught"], row["fully_hidden"]) == (1, 0)
    assert report["leaked_texts"] == ["A"]
    assert report["leak_rate"] == 1.0


def test_scrum_536_two_spans_together_hide_one_identifier() -> None:
    text = "عنواني ١٤ شارع النصر المعادي"
    value = "١٤ شارع النصر المعادي"
    report = evaluate(
        [case("A", text, [("address", value)])],
        FakeDetector(
            {
                text: [
                    span_of(text, "١٤ شارع", "address"),
                    span_of(text, "النصر المعادي", "address"),
                ]
            }
        ),
    )
    assert report["per_type"]["address"]["fully_hidden"] == 1


def test_scrum_536_missed_identifier_leaks_and_is_listed() -> None:
    text = "اسمي منى"
    report = evaluate([case("A", text, [("person", "منى")])], FakeDetector({}))
    assert report["per_type"]["person"]["caught"] == 0
    assert report["missed_identifiers"] == [
        {"id": "A", "type": "person", "text": "منى"}
    ]


def test_scrum_536_hiding_text_that_is_not_an_identifier_is_over_redaction() -> None:
    clean = "القانون رقم 14 لسنة 2025"
    report = evaluate(
        [case("N", clean, [])],
        FakeDetector({clean: [span_of(clean, "14 لسنة 2025", "case_number")]}),
    )
    assert report["over_redacted_texts"] == ["N"]
    assert report["over_redaction_rate"] == 1.0
    assert report["false_positive_spans"][0]["text"] == "14 لسنة 2025"
    assert report["leak_rate"] is None


def test_scrum_536_wrong_type_still_hides_but_is_counted() -> None:
    text = "الرقم 29005120101234"
    report = evaluate(
        [case("A", text, [("national_id", "29005120101234")])],
        FakeDetector({text: [span_of(text, "29005120101234", "phone")]}),
    )
    assert report["per_type"]["national_id"]["fully_hidden"] == 1
    assert report["type_mixups"] == 1


def test_scrum_536_real_detector_on_the_test_set(tmp_path: Path) -> None:
    cases = load_set(DEFAULT_SET)
    report = evaluate(cases, RuleBasedDetector())
    assert report["texts"] == len(cases)
    assert report["identifiers"] == sum(len(c["spans"]) for c in cases)
    for row in report["per_type"].values():
        assert 0 <= row["fully_hidden"] <= row["caught"] <= row["marked"]
    assert "| Type |" in markdown_table(report)

    out = tmp_path / "report.json"
    assert main(["--output", str(out)]) == 0
    assert out.exists()
