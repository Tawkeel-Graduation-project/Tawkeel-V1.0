"""Benchmark local Arabic NER models for redaction (SCRUM-530).

The rule-based detector (SCRUM-483) finds names only after a title or role
word. This script adds an NER model's names on top of the rules and scores the
result on the SCRUM-535 test set with the SCRUM-536 metrics
(``scripts/eval_redaction.py``), so the gain and the cost are measured the
same way.

It needs ``transformers`` and ``torch``, which are not backend dependencies.
Run it in a separate environment:

    uv venv nerenv
    uv pip install --python nerenv torch --index-url https://download.pytorch.org/whl/cpu
    uv pip install --python nerenv "transformers<5" pydantic-settings sqlalchemy
    nerenv/Scripts/python scripts/benchmark_ner.py \\
        --model CAMeL-Lab/bert-base-arabic-camelbert-msa-ner

Models run locally on the CPU. Nothing is sent outside.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
for path in (REPO_ROOT, BACKEND_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from services.llm.redaction.detector_rules import RuleBasedDetector  # noqa: E402

from scripts.eval_redaction import DEFAULT_SET, evaluate, load_set  # noqa: E402

DEFAULT_OUTPUT = BACKEND_DIR / "data" / "eval" / "results" / "ner_benchmark.json"

# NER labels -> redaction types. CAMeL models use PERS / LOC / ORG / MISC.
LABEL_TYPES = {"PERS": "person", "PER": "person", "LOC": "address"}

# A token-classification pipeline: text -> [{"entity_group", "start", "end",
# "score", ...}], as ``transformers.pipeline(..., aggregation_strategy=...)``.
NerPipeline = Callable[[str], list[dict[str, Any]]]


@dataclass(frozen=True)
class NerSpan:
    entity_type: str
    start: int
    end: int
    text: str


class NerDetector:
    """Turns NER output into redaction spans for the chosen labels."""

    def __init__(
        self,
        pipeline: NerPipeline,
        labels: Iterable[str] = ("PERS", "PER"),
        min_score: float = 0.5,
    ) -> None:
        self.pipeline = pipeline
        self.labels = set(labels)
        self.min_score = min_score

    def detect(self, text: str) -> list[NerSpan]:
        spans = []
        for entity in self.pipeline(text):
            label = entity.get("entity_group") or entity.get("entity", "")
            label = label.removeprefix("B-").removeprefix("I-")
            if label not in self.labels or entity.get("score", 0) < self.min_score:
                continue
            start, end = int(entity["start"]), int(entity["end"])
            if end <= start:
                continue
            spans.append(
                NerSpan(
                    LABEL_TYPES.get(label, label.lower()), start, end, text[start:end]
                )
            )
        return spans


class CombinedDetector:
    """Every span from every detector."""

    def __init__(self, detectors: Sequence[Any]) -> None:
        self.detectors = detectors

    def detect(self, text: str) -> list[Any]:
        return [span for d in self.detectors for span in d.detect(text)]


def summary(report: dict[str, Any]) -> dict[str, Any]:
    person = report["per_type"].get("person", {})
    address = report["per_type"].get("address", {})
    return {
        "person_fully_hidden": person.get("fully_hidden"),
        "address_fully_hidden": address.get("fully_hidden"),
        "identifiers_fully_hidden": round(
            report["recall_fully_hidden"] * report["identifiers"]
        ),
        "identifiers": report["identifiers"],
        "leaked_texts": len(report["leaked_texts"]),
        "over_redacted_texts": len(report["over_redacted_texts"]),
        "false_positive_spans": len(report["false_positive_spans"]),
    }


def timed(detector: Any, cases: list[dict[str, Any]]) -> tuple[dict[str, Any], float]:
    started = time.perf_counter()
    report = evaluate(cases, detector)
    return report, round((time.perf_counter() - started) * 1000 / len(cases), 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", action="append", required=True)
    parser.add_argument("--set", type=Path, default=DEFAULT_SET)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--min-score", type=float, default=0.5)
    args = parser.parse_args(argv)

    from transformers import pipeline  # not a backend dependency

    cases = load_set(args.set)
    rules = RuleBasedDetector()
    report, ms = timed(rules, cases)
    runs = [{"name": "rules only", "ms_per_text": ms, **summary(report)}]
    details: dict[str, Any] = {"rules only": report}

    for model in args.model:
        ner = pipeline(
            "token-classification", model=model, aggregation_strategy="simple"
        )
        for labels, name in (
            (("PERS", "PER"), f"rules + {model} names"),
            (("PERS", "PER", "LOC"), f"rules + {model} names and places"),
        ):
            detector = CombinedDetector(
                [rules, NerDetector(ner, labels=labels, min_score=args.min_score)]
            )
            report, ms = timed(detector, cases)
            runs.append({"name": name, "ms_per_text": ms, **summary(report)})
            details[name] = report
        del ner

    out = {"test_set": args.set.name, "min_score": args.min_score, "runs": runs}
    out["details"] = details
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    for run in runs:
        print(json.dumps(run, ensure_ascii=False))
    print(f"Report written to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
