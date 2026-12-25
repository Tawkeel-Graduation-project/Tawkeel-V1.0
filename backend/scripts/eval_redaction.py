"""Leak rate and recall of the redaction detector, per identifier type (SCRUM-536).

Runs a detector over the annotated texts in
``backend/data/eval/redaction_test_set.jsonl`` (SCRUM-535) and compares what it
finds with the marked identifiers.

For each marked identifier:

- **caught:** at least one detected span overlaps it;
- **fully hidden:** every letter and digit of it is inside a detected span
  (spaces and punctuation don't count). Only this keeps it from the model: a
  half-hidden phone number still leaks digits.

Reported:

- recall per type, both ways (caught / fully hidden);
- **leak rate:** the share of texts with identifiers where at least one
  identifier is not fully hidden;
- **over-redaction:** detected spans that overlap no marked identifier, and
  the share of texts with no identifiers where something was hidden anyway.

Detected types are not compared with marked types: for leaking, hiding a
phone number as an ID still hides it. Type mix-ups are counted separately.

Usage (from backend/):
    uv run python scripts/eval_redaction.py
    uv run python scripts/eval_redaction.py --output data/eval/results/my_run.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Protocol

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
for path in (REPO_ROOT, BACKEND_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from services.llm.redaction.detector_rules import RuleBasedDetector  # noqa: E402

DEFAULT_SET = BACKEND_DIR / "data" / "eval" / "redaction_test_set.jsonl"
DEFAULT_OUTPUT = BACKEND_DIR / "data" / "eval" / "results" / "redaction_rules.json"


class SpanLike(Protocol):
    start: int
    end: int
    text: str

    @property
    def entity_type(self) -> Any: ...


class DetectorLike(Protocol):
    def detect(self, text: str) -> Iterable[SpanLike]: ...


def load_set(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _type_name(entity_type: Any) -> str:
    return str(getattr(entity_type, "value", entity_type))


def _covered(text: str, start: int, end: int, detected: list[SpanLike]) -> bool:
    """True when every letter and digit in text[start:end] is inside a span."""
    hidden = {i for s in detected for i in range(max(start, s.start), min(end, s.end))}
    return all(i in hidden for i in range(start, end) if text[i].isalnum())


def _overlaps(start: int, end: int, span: SpanLike) -> bool:
    return span.start < end and start < span.end


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def evaluate(cases: list[dict[str, Any]], detector: DetectorLike) -> dict[str, Any]:
    by_type: dict[str, dict[str, int]] = {}
    leaked_texts: list[str] = []
    over_redacted_texts: list[str] = []
    false_positives: list[dict[str, str]] = []
    misses: list[dict[str, str]] = []
    type_mixups = 0
    with_ids = 0
    without_ids = 0

    for case in cases:
        detected = list(detector.detect(case["text"]))
        gold = case["spans"]
        if gold:
            with_ids += 1
        else:
            without_ids += 1
            if detected:
                over_redacted_texts.append(case["id"])

        leaked = False
        for mark in gold:
            counts = by_type.setdefault(
                mark["type"], {"marked": 0, "caught": 0, "fully_hidden": 0}
            )
            counts["marked"] += 1
            hits = [s for s in detected if _overlaps(mark["start"], mark["end"], s)]
            if hits:
                counts["caught"] += 1
                if all(_type_name(s.entity_type) != mark["type"] for s in hits):
                    type_mixups += 1
            if _covered(case["text"], mark["start"], mark["end"], detected):
                counts["fully_hidden"] += 1
            else:
                leaked = True
                misses.append(
                    {"id": case["id"], "type": mark["type"], "text": mark["text"]}
                )
        if leaked:
            leaked_texts.append(case["id"])

        for span in detected:
            if not any(_overlaps(m["start"], m["end"], span) for m in gold):
                false_positives.append(
                    {
                        "id": case["id"],
                        "type": _type_name(span.entity_type),
                        "text": span.text,
                    }
                )

    per_type = {
        name: {
            **counts,
            "recall_caught": _rate(counts["caught"], counts["marked"]),
            "recall_fully_hidden": _rate(counts["fully_hidden"], counts["marked"]),
        }
        for name, counts in sorted(by_type.items())
    }
    marked = sum(c["marked"] for c in by_type.values())
    hidden = sum(c["fully_hidden"] for c in by_type.values())
    return {
        "texts": len(cases),
        "texts_with_identifiers": with_ids,
        "texts_without_identifiers": without_ids,
        "identifiers": marked,
        "recall_fully_hidden": _rate(hidden, marked),
        "leak_rate": _rate(len(leaked_texts), with_ids),
        "leaked_texts": leaked_texts,
        "over_redaction_rate": _rate(len(over_redacted_texts), without_ids),
        "over_redacted_texts": over_redacted_texts,
        "false_positive_spans": false_positives,
        "type_mixups": type_mixups,
        "per_type": per_type,
        "missed_identifiers": misses,
    }


def markdown_table(report: dict[str, Any]) -> str:
    lines = [
        "| Type | Marked | Caught | Fully hidden |",
        "|---|---|---|---|",
    ]
    for name, row in report["per_type"].items():
        lines.append(
            f"| {name} | {row['marked']} | {row['caught']} | {row['fully_hidden']} |"
        )
    lines += [
        "",
        f"Leak rate: {len(report['leaked_texts'])} of "
        f"{report['texts_with_identifiers']} texts with identifiers "
        f"({report['leak_rate']}).",
        f"Over-redaction: {len(report['over_redacted_texts'])} of "
        f"{report['texts_without_identifiers']} texts without identifiers "
        f"({report['over_redaction_rate']}); "
        f"{len(report['false_positive_spans'])} spans hidden that are not identifiers.",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--set", type=Path, default=DEFAULT_SET)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)

    report = {
        "detector": "RuleBasedDetector",
        "test_set": args.set.name,
        **evaluate(load_set(args.set), RuleBasedDetector()),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(markdown_table(report))
    print(f"Report written to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
