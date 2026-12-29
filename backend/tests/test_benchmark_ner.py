"""SCRUM-530: turning NER model output into redaction spans.

The models themselves need transformers and torch, which are not backend
dependencies, so these tests use a fake pipeline with the same output shape.
"""

from services.llm.redaction.detector_rules import RuleBasedDetector

from scripts.benchmark_ner import CombinedDetector, NerDetector, summary
from scripts.eval_redaction import evaluate

TEXT = "أنا هالة منصور وساكنة في الجيزة"


def fake_pipeline(text: str) -> list[dict]:
    return [
        {"entity_group": "PERS", "start": 4, "end": 14, "score": 0.98},
        {"entity_group": "LOC", "start": 25, "end": 31, "score": 0.95},
        {"entity_group": "PERS", "start": 0, "end": 3, "score": 0.30},
        {"entity_group": "ORG", "start": 15, "end": 20, "score": 0.99},
    ]


def test_scrum_530_names_only_by_default() -> None:
    spans = NerDetector(fake_pipeline).detect(TEXT)
    assert [(s.entity_type, s.text) for s in spans] == [("person", "هالة منصور")]


def test_scrum_530_places_when_asked() -> None:
    spans = NerDetector(fake_pipeline, labels=("PERS", "LOC")).detect(TEXT)
    assert [(s.entity_type, s.text) for s in spans] == [
        ("person", "هالة منصور"),
        ("address", "الجيزة"),
    ]


def test_scrum_530_low_scores_are_dropped() -> None:
    spans = NerDetector(fake_pipeline, min_score=0.2).detect(TEXT)
    assert len(spans) == 2


def test_scrum_530_token_level_labels_are_read() -> None:
    def tokens(text: str) -> list[dict]:
        return [{"entity": "B-PERS", "start": 4, "end": 8, "score": 0.9}]

    assert NerDetector(tokens).detect(TEXT)[0].text == "هالة"


def test_scrum_530_rules_and_model_together_on_a_text() -> None:
    bare_text = "هالة منصور اتصلت بالمكتب أمس"

    def bare_pipeline(text: str) -> list[dict]:
        return [{"entity_group": "PERS", "start": 0, "end": 10, "score": 0.98}]

    case = {
        "id": "A",
        "text": bare_text,
        "spans": [{"type": "person", "start": 0, "end": 10, "text": "هالة منصور"}],
    }
    rules_only = evaluate([case], RuleBasedDetector())
    combined = evaluate(
        [case], CombinedDetector([RuleBasedDetector(), NerDetector(bare_pipeline)])
    )
    assert rules_only["per_type"]["person"]["fully_hidden"] == 0
    assert combined["per_type"]["person"]["fully_hidden"] == 1
    assert summary(combined)["leaked_texts"] == 0
