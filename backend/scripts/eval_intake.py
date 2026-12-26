"""Intake agent evaluation: metrics and scoring (SCRUM-429, story SCRUM-284).

Two modes (run from backend/):

    uv run python scripts/eval_intake.py --out eval_out            # replay (default)
    uv run python scripts/eval_intake.py --mode score \
        --predictions eval_out/predictions.jsonl --out eval_out

``replay`` feeds each record's CLIENT turns, in order, to the real intake agent
(``services.intake.service.advance_intake``: the same agent turn, summary and
summary validation as the app, minus the database) with the configured
``LLM_PROVIDER``. It stops when the intake completes; if the client turns run
out first it sends "خلاص" (the client saying they are done), as the app's
client would, so every record ends with a summary and its flags. Calls are
metered with purpose ``eval``; with ``openai`` they go through the same
redaction filter as the app (placeholders kept in memory for the run) and the
spend is recorded in the app database's usage ledger.
``score`` re-scores a saved predictions.jsonl without calling any model.

Gold values. The test set (``data/eval/intake_test_set.jsonl``) was written for
the summary validator: some of its summary values are wrong ON PURPOSE (a field
listed in ``expected_flags``) and some came from a review edit, not the chat
(``client_edited``). So:

- completeness gold = required fields marked ``provided``, minus client-edited
  ones (the client said something about them in the chat);
- preservation gold = those, minus the deliberately wrong (flagged) ones;
- ``not_provided`` fields are gold "the client did not say".

Metrics (per record, then pooled over all records, i.e. micro-averaged):

- completeness = completeness-gold fields the agent filled (status
  ``provided``) / completeness-gold fields.
- preservation = preservation-gold fields whose agent value matches / those
  fields. Matching, after Arabic normalization (``normalize_for_match``:
  digits, alef/ya/ta-marbuta, diacritics, punctuation): ``exact`` if the keys
  (niche, urgency) or normalized texts are equal; else ``fuzzy`` if, for
  key_dates/budget, the numbers and months are the same sets ("15 يناير 2026"
  == "١٥ يناير ٢٠٢٦", "3,000" == "3000", "ماي" == "مايو"), or, for free text, at
  least TOKEN_OVERLAP_THRESHOLD of the expected content words (validator's
  stopwords removed, a leading "ال" dropped) appear in the agent's value.
  Missing/unfilled counts as no match. No LLM judge unless ``--judge``.
- unsupported rate = agent-filled values (any field) that are unsupported /
  agent-filled values. A value is unsupported if (1) the gold says
  ``not_provided`` (contradiction), or (2) it is niche/urgency and contradicts
  the client's own quotes for it (the record's ``evidence``, validator's
  ``mismatch``), or (3) for other fields: it has a number or month the client
  never wrote, or it has content words and none of them appears in the
  client's turns or chat questions (the record's evidence quotes are taken
  from those turns). Assistant turns never count as the client's words.
- flags precision/recall: the summary validator's (field, issue) flags on the
  test set's reference summary vs ``expected_flags`` (the agent's own summary
  has different values, so its flags are reported separately as counts).
- also: completion rate (completed before the client turns ran out), turns
  used, per-field and per-niche breakdowns.

Outputs (``--out DIR``): ``predictions.jsonl`` (replay only: raw agent
outputs) and ``results.json`` (metrics, per-record details, provider, model,
git commit, timestamp); a short Markdown table goes to stdout. Exit code 0 even
when scores are low; 2 on invalid input; a crash exits non-zero.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
for path in (REPO_ROOT, BACKEND_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from services.intake.agent import new_intake_state  # noqa: E402
from services.intake.case_summary import client_messages  # noqa: E402
from services.intake.evidence import normalize_for_match  # noqa: E402
from services.intake.fields import (  # noqa: E402
    ALL_FIELDS,
    REQUIRED_FIELDS,
    FieldStatus,
    IntakeField,
)
from services.intake.validation import (  # noqa: E402
    _check_classification,
    _check_text,
    _ClientText,
    _content_words,
    _months_in,
    _numbers_in,
    validate_summary,
)
from services.llm.models import LLMMessage, LLMParameters  # noqa: E402
from services.llm.provider import BaseLLMProvider  # noqa: E402
from services.llm.redaction.scope import RedactionScope, in_scope  # noqa: E402

DEFAULT_SET = BACKEND_DIR / "data" / "eval" / "intake_test_set.jsonl"
TOKEN_OVERLAP_THRESHOLD = 0.5
CLIENT_DONE_MESSAGE = "خلاص"
KEY_FIELDS = {IntakeField.NICHE.value, IntakeField.URGENCY.value}
NUMERIC_FIELDS = {IntakeField.KEY_DATES.value, IntakeField.BUDGET.value}
FIELD_NAMES = [f.value for f in ALL_FIELDS]
REQUIRED = {f.value for f in REQUIRED_FIELDS}
PROVIDED = FieldStatus.PROVIDED.value
NOT_PROVIDED = FieldStatus.NOT_PROVIDED.value


class InvalidInputError(Exception):
    """The test set or predictions file is not usable (exit code 2)."""


# --- input ----------------------------------------------------------------------


def read_jsonl(path: Path, required: tuple[str, ...]) -> list[dict[str, Any]]:
    """One JSON object per non-empty line, each with the ``required`` keys."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise InvalidInputError(f"{path}: cannot read ({exc.strerror})") from exc
    rows = []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise InvalidInputError(
                f"{path}:{number}: invalid JSON ({exc.msg})"
            ) from exc
        if not isinstance(row, dict):
            raise InvalidInputError(f"{path}:{number}: expected a JSON object")
        missing = [k for k in required if k not in row]
        if missing:
            raise InvalidInputError(f"{path}:{number}: missing {', '.join(missing)}")
        rows.append(row)
    if not rows:
        raise InvalidInputError(f"{path}: no records")
    ids = [r["id"] for r in rows]
    if len(set(ids)) != len(ids):
        raise InvalidInputError(f"{path}: duplicate ids")
    return rows


def load_test_set(path: Path) -> list[dict[str, Any]]:
    return read_jsonl(path, ("id", "turns", "fields", "evidence", "expected_flags"))


def load_predictions(path: Path, records: list[dict[str, Any]]) -> dict[str, dict]:
    rows = read_jsonl(path, ("id", "fields", "flags"))
    known = {r["id"] for r in records}
    unknown = sorted({r["id"] for r in rows} - known)
    if unknown:
        raise InvalidInputError(f"{path}: ids not in the test set: {unknown}")
    return {r["id"]: r for r in rows}


# --- matching -------------------------------------------------------------------


def _tokens(text: str) -> set[str]:
    words = _content_words(normalize_for_match(text))
    return {w[2:] if w.startswith("ال") and len(w) > 4 else w for w in words}


def _date_parts(text: str) -> tuple[set[str], set[int]]:
    return _numbers_in(text), _months_in(normalize_for_match(text))


def match_value(field: str, expected: str, got: str | None) -> str | None:
    """``"exact"``, ``"fuzzy"`` or None (no match); see the module docstring."""
    if not got:
        return None
    if field in KEY_FIELDS:
        return "exact" if expected.strip() == got.strip() else None
    if normalize_for_match(expected) == normalize_for_match(got):
        return "exact"
    want_numbers, want_months = _date_parts(expected)
    if field in NUMERIC_FIELDS and (want_numbers or want_months):
        return "fuzzy" if (want_numbers, want_months) == _date_parts(got) else None
    want = _tokens(expected)
    if not want:
        return None
    overlap = len(want & _tokens(got)) / len(want)
    return "fuzzy" if overlap >= TOKEN_OVERLAP_THRESHOLD else None


def unsupported_reason(
    field: str,
    value: str,
    client: _ClientText,
    quotes: list[str],
    gold_status: str | None,
) -> str | None:
    """Why ``value`` is unsupported by what the client said, or None."""
    if gold_status == NOT_PROVIDED:
        return "contradicts_not_provided"
    if field in KEY_FIELDS:
        found = _check_classification(IntakeField(field), value, quotes)
        return found["issue"] if found else None
    flags = _check_text(value, client)
    if flags:
        return flags[0]["issue"]
    words = _content_words(normalize_for_match(value))
    if words and not words & client.words:
        return "no_source"
    return None


# --- gold and flags -------------------------------------------------------------


def build_intake(record: dict[str, Any]) -> dict[str, Any]:
    """The record's reference summary as an intake state (as the test-set test)."""
    data = new_intake_state()
    data["turns"] = record["turns"]
    for key, entry in record["fields"].items():
        data["fields"][key] = dict(entry)
    data["case_summary"] = {
        "version": "intake-summary-v1",
        "source": "generated",
        "overview": record.get("overview"),
        "evidence": record.get("evidence", {}),
        "cited_articles": [],
        "client_edited": record.get("client_edited") or [],
        "overrides": [],
    }
    return data


def gold(record: dict[str, Any]) -> dict[str, list[str]]:
    edited = set(record.get("client_edited") or [])
    flagged = {f["field"] for f in record["expected_flags"]}
    provided = [
        k
        for k, v in record["fields"].items()
        if v["status"] == PROVIDED and k not in edited
    ]
    return {
        "completeness": [k for k in provided if k in REQUIRED],
        "preservation": [k for k in provided if k not in flagged],
        "not_provided": [
            k for k, v in record["fields"].items() if v["status"] == NOT_PROVIDED
        ],
    }


def flag_pairs(flags: dict[str, list[dict[str, Any]]]) -> set[tuple[str, str]]:
    return {(field, f["issue"]) for field, items in flags.items() for f in items}


def reference_flags(record: dict[str, Any]) -> set[tuple[str, str]]:
    intake = build_intake(record)
    result = validate_summary(intake, client_messages(intake, record["legal_chat"]))
    return flag_pairs(result["flags"])


def _client_text(record: dict[str, Any]) -> _ClientText:
    texts = [t["content"] for t in record["turns"] if t["role"] == "client"]
    return _ClientText(texts + list(record.get("legal_chat") or []))


# --- scoring --------------------------------------------------------------------


def score_record(record: dict[str, Any], prediction: dict[str, Any]) -> dict[str, Any]:
    g = gold(record)
    fields = prediction["fields"]

    def value(name: str) -> str | None:
        entry = fields.get(name) or {}
        return entry.get("value") if entry.get("status") == PROVIDED else None

    status = {k: v["status"] for k, v in record["fields"].items()}
    client = _client_text(record)
    per_field: dict[str, dict[str, Any]] = {}
    for name in g["completeness"]:
        per_field.setdefault(name, {})["filled"] = value(name) is not None
    for name in g["preservation"]:
        per_field.setdefault(name, {})["match"] = match_value(
            name, str(record["fields"][name]["value"]), value(name)
        )
    for name in FIELD_NAMES:
        got = value(name)
        if got is None:
            continue
        reason = unsupported_reason(
            name,
            str(got),
            client,
            record["evidence"].get(name) or [],
            status.get(name),
        )
        per_field.setdefault(name, {})["unsupported"] = reason
    expected = {(f["field"], f["issue"]) for f in record["expected_flags"]}
    got_flags = reference_flags(record)
    matches = [d["match"] for d in per_field.values() if "match" in d]
    filled = [d for d in per_field.values() if "unsupported" in d]
    return {
        "id": record["id"],
        # Only a trusted niche groups records (IT-06's is wrong on purpose).
        "niche": (
            record["fields"]["niche"]["value"]
            if "niche" in g["preservation"]
            else "unspecified"
        ),
        "completeness": [
            sum(d.get("filled", False) for d in per_field.values()),
            len(g["completeness"]),
        ],
        "preservation": [sum(m is not None for m in matches), len(matches)],
        "exact": sum(m == "exact" for m in matches),
        "fuzzy": sum(m == "fuzzy" for m in matches),
        "unsupported": [sum(d["unsupported"] is not None for d in filled), len(filled)],
        "flags": {
            "tp": len(got_flags & expected),
            "fp": len(got_flags - expected),
            "fn": len(expected - got_flags),
        },
        "agent_flags": sorted(flag_pairs(prediction["flags"])),
        "completed": bool(prediction.get("completed_naturally")),
        "client_turns_used": prediction.get("client_turns_used"),
        "agent_questions": prediction.get("agent_questions"),
        "fields": per_field,
    }


def _rate(pair: list[int]) -> float | None:
    return round(pair[0] / pair[1], 4) if pair[1] else None


def _pool(details: list[dict[str, Any]], key: str) -> list[int]:
    return [sum(d[key][0] for d in details), sum(d[key][1] for d in details)]


def aggregate(details: list[dict[str, Any]]) -> dict[str, Any]:
    tp, fp, fn = (sum(d["flags"][k] for d in details) for k in ("tp", "fp", "fn"))
    per_field: dict[str, dict[str, list[int]]] = defaultdict(
        lambda: {"completeness": [0, 0], "preservation": [0, 0], "unsupported": [0, 0]}
    )
    for d in details:
        for name, f in d["fields"].items():
            row = per_field[name]
            if "filled" in f:
                row["completeness"][0] += f["filled"]
                row["completeness"][1] += 1
            if "match" in f:
                row["preservation"][0] += f["match"] is not None
                row["preservation"][1] += 1
            if "unsupported" in f:
                row["unsupported"][0] += f["unsupported"] is not None
                row["unsupported"][1] += 1
    by_niche: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for d in details:
        by_niche[d["niche"]].append(d)
    turns = [d["client_turns_used"] or 0 for d in details]

    def summary(group: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "records": len(group),
            **{
                key: {"count": _pool(group, key), "rate": _rate(_pool(group, key))}
                for key in ("completeness", "preservation", "unsupported")
            },
        }

    return {
        **summary(details),
        "preservation_exact": sum(d["exact"] for d in details),
        "preservation_fuzzy": sum(d["fuzzy"] for d in details),
        "flags": {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": round(tp / (tp + fp), 4) if tp + fp else None,
            "recall": round(tp / (tp + fn), 4) if tp + fn else None,
        },
        "agent_summary_flags": sum(len(d["agent_flags"]) for d in details),
        "completion_rate": round(
            sum(d["completed"] for d in details) / len(details), 4
        ),
        "client_turns_used": {
            "total": sum(turns),
            "mean": round(sum(turns) / len(turns), 2),
        },
        "per_field": {
            name: {k: {"count": v, "rate": _rate(v)} for k, v in row.items()}
            for name, row in sorted(per_field.items())
        },
        "per_niche": {n: summary(g) for n, g in sorted(by_niche.items())},
    }


def _pct(pair: list[int]) -> str:
    return f"{pair[0] / pair[1]:.0%} ({pair[0]}/{pair[1]})" if pair[1] else "n/a"


def markdown(results: dict[str, Any]) -> str:
    m = results["metrics"]
    f = m["flags"]

    def num(x: float | None) -> str:
        return "n/a" if x is None else f"{x:.2f}"

    lines = [
        f"### Intake eval: {results['provider']} / {results['model']}"
        f" ({len(results['records'])} records)",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Required-field completeness | {_pct(m['completeness']['count'])} |",
        f"| Factual preservation | {_pct(m['preservation']['count'])}"
        f" (exact {m['preservation_exact']}, fuzzy {m['preservation_fuzzy']}) |",
        f"| Unsupported-information rate | {_pct(m['unsupported']['count'])} |",
        f"| Flags precision / recall | {num(f['precision'])} / {num(f['recall'])}"
        f" (tp {f['tp']}, fp {f['fp']}, fn {f['fn']}) |",
        f"| Flags on the agent's summaries | {m['agent_summary_flags']} |",
        f"| Completion rate | {m['completion_rate']:.0%} |",
        f"| Client turns used | {m['client_turns_used']['total']}"
        f" (mean {m['client_turns_used']['mean']}) |",
    ]
    if results.get("judge"):
        j = results["judge"]
        lines.append(f"| LLM judge: same fact (separate) | {_pct(j['agree'])} |")
    return "\n".join(lines)


# --- replay ---------------------------------------------------------------------


def _context(record: dict[str, Any]) -> list[dict[str, Any]]:
    """The legal chat carried into the intake. Assistant turns before the first
    client turn are that chat's answers when there was a chat."""
    messages = [{"role": "user", "content": q} for q in record["legal_chat"]]
    if record["legal_chat"]:
        for turn in record["turns"]:
            if turn["role"] != "assistant":
                break
            messages.append({"role": "assistant", "content": turn["content"]})
    return messages


async def replay_record(
    provider: BaseLLMProvider, record: dict[str, Any]
) -> dict[str, Any]:
    from services.intake.service import advance_intake

    context = _context(record)
    scope = RedactionScope("conversation", uuid.uuid4())

    async def step(state: dict[str, Any], text: str | None) -> dict[str, Any]:
        outcome = await advance_intake(
            provider,
            state,
            text,
            opening_context=list(record["legal_chat"]),
            context_messages=context,
            scope=scope,
            summary_provider=provider,
        )
        return outcome.state

    state = await step(new_intake_state(), None)
    used = 0
    for turn in record["turns"]:
        if state["complete"]:
            break
        if turn["role"] == "client":
            state = await step(state, turn["content"])
            used += 1
    completed = state["complete"]
    if not completed:
        state = await step(state, CLIENT_DONE_MESSAGE)
    meta = state.get("case_summary") or {}
    return {
        "id": record["id"],
        "provider": provider.name,
        "model": provider.model_name,
        "fields": state["fields"],
        "flags": (state.get("validation") or {}).get("flags", {}),
        "overview": meta.get("overview"),
        "summary_source": meta.get("source"),
        "complete": state["complete"],
        "completed_naturally": completed,
        "exit_reason": state.get("exit_reason"),
        "agent_questions": state.get("agent_questions"),
        "client_turns_used": used,
    }


async def replay(
    provider: BaseLLMProvider, records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    return [await replay_record(provider, r) for r in records]


# --- optional LLM judge ---------------------------------------------------------

JUDGE_SYSTEM = (
    "You compare two values of one field of a legal intake summary. Reply with "
    "only YES if the second value states the same fact as the first (wording "
    "may differ), otherwise only NO."
)


async def judge(
    provider: BaseLLMProvider,
    records: list[dict[str, Any]],
    predictions: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """LLM judgement of preservation for free-text fields; reported apart."""
    agree, total, items = 0, 0, []
    for record in records:
        fields = predictions[record["id"]]["fields"]
        scope = RedactionScope("conversation", uuid.uuid4())
        for name in gold(record)["preservation"]:
            if name in KEY_FIELDS:
                continue
            entry = fields.get(name) or {}
            got = entry.get("value") if entry.get("status") == PROVIDED else None
            yes = False
            if got:
                reply = await in_scope(
                    scope,
                    provider.agenerate(
                        [
                            LLMMessage.system(JUDGE_SYSTEM),
                            LLMMessage.user(
                                f"Field: {name}\nFirst: "
                                f"{record['fields'][name]['value']}\nSecond: {got}"
                            ),
                        ],
                        LLMParameters(temperature=0.0, max_tokens=5),
                    ),
                )
                answer = reply.content.strip().upper()
                yes = answer.startswith("YES") or answer.startswith("نعم")
            agree += yes
            total += 1
            items.append({"id": record["id"], "field": name, "same": yes})
    return {"agree": [agree, total], "rate": _rate([agree, total]), "items": items}


# --- runtime --------------------------------------------------------------------


class _RecordingLedger:
    """Keeps the run's usage rows for the totals; also writes them to ``inner``
    (the app database's ledger) when the provider costs money."""

    def __init__(self, inner: Any = None) -> None:
        self.inner = inner
        self.entries: list[Any] = []

    def spent_micros(self, start: datetime, end: datetime) -> int:
        return self.inner.spent_micros(start, end) if self.inner else 0

    def tokens_used(self, context: Any, start: datetime, end: datetime) -> int:
        return self.inner.tokens_used(context, start, end) if self.inner else 0

    def record(self, entry: Any) -> None:
        self.entries.append(entry)
        if self.inner:
            self.inner.record(entry)

    def claim_alert(self, *args: Any) -> bool:
        return self.inner.claim_alert(*args) if self.inner else False


def build_provider() -> tuple[BaseLLMProvider, _RecordingLedger]:
    """The configured provider, metered with purpose ``eval``; for openai the
    app's redaction filter (in-memory placeholders) and spend ledger."""
    from services.llm.factory import get_llm_provider
    from services.llm.fallback import primary_of
    from services.llm.outbound import register_outbound_filter
    from services.llm.redaction.outbound_filter import build_default_outbound_filter
    from services.llm.redaction.store import InMemoryPlaceholderStore
    from services.llm.usage import (
        EVAL,
        FREE_PROVIDERS,
        Meter,
        bind_usage,
        configure_meter,
    )

    from app.core.config import get_settings

    settings = get_settings()
    provider = primary_of(get_llm_provider(settings))  # never the fallback (SCRUM-487)
    register_outbound_filter(
        build_default_outbound_filter(store=InMemoryPlaceholderStore())
    )
    if provider.name in FREE_PROVIDERS:
        ledger = _RecordingLedger()
        configure_meter(Meter(ledger))
    else:
        from app.llm.metering import build_meter

        meter = build_meter(settings)
        ledger = _RecordingLedger(meter.ledger)
        meter.ledger = ledger
        configure_meter(meter)
    from services.llm.usage import get_meter

    get_meter().require_configured(provider.name, provider.model_name)
    return bind_usage(provider, purpose=EVAL), ledger


def git_commit() -> str | None:
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def build_results(
    records: list[dict[str, Any]],
    predictions: dict[str, dict[str, Any]],
    *,
    mode: str,
    test_set: Path,
) -> dict[str, Any]:
    details = [score_record(r, predictions[r["id"]]) for r in records]
    first = next(iter(predictions.values()))
    return {
        "mode": mode,
        "test_set": str(test_set),
        "provider": first.get("provider", "unknown"),
        "model": first.get("model", "unknown"),
        "git_commit": git_commit(),
        "timestamp": datetime.now(UTC).isoformat(),
        # Intake and summary calls are structured: temperature 0. The provider
        # layer has no seed parameter, so none is set.
        "temperature": 0.0,
        "seed": None,
        "token_overlap_threshold": TOKEN_OVERLAP_THRESHOLD,
        "metrics": aggregate(details),
        "records": details,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--mode", choices=("replay", "score"), default="replay")
    parser.add_argument("--test-set", type=Path, default=DEFAULT_SET)
    parser.add_argument("--predictions", type=Path, help="score mode: saved run")
    parser.add_argument("--out", type=Path, help="directory for the output files")
    parser.add_argument(
        "--judge", action="store_true", help="also ask the configured LLM (separate)"
    )
    args = parser.parse_args(argv)
    try:
        records = load_test_set(args.test_set)
        ledger = None
        if args.mode == "score":
            if args.predictions is None:
                raise InvalidInputError("--mode score needs --predictions FILE")
            predictions = load_predictions(args.predictions, records)
            missing = [r["id"] for r in records if r["id"] not in predictions]
            if missing:
                raise InvalidInputError(
                    f"{args.predictions}: no prediction for {missing}"
                )
        if args.mode == "replay" or args.judge:
            provider, ledger = build_provider()
        if args.mode == "replay":
            rows = asyncio.run(replay(provider, records))
            predictions = {p["id"]: p for p in rows}
    except InvalidInputError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    results = build_results(
        records, predictions, mode=args.mode, test_set=args.test_set
    )
    if args.judge:
        results["judge"] = asyncio.run(judge(provider, records, predictions))
    if ledger is not None:
        results["usage"] = {
            "calls": len(ledger.entries),
            "total_tokens": sum(e.total_tokens for e in ledger.entries),
            "cost_usd_micros": sum(e.cost_usd_micros for e in ledger.entries),
        }
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        if args.mode == "replay":
            with open(args.out / "predictions.jsonl", "w", encoding="utf-8") as f:
                for r in records:
                    f.write(json.dumps(predictions[r["id"]], ensure_ascii=False) + "\n")
        (args.out / "results.json").write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print(markdown(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
