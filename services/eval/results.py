"""Read the saved evaluation runs (SCRUM-439 run history, SCRUM-438 results).

The eval scripts write one JSON file per run into ``data/eval/results/``:

- ``backend/scripts/rag_prompt_eval.py``: RAG answer prompt runs (``label``,
  ``model``, ``date``, ``metrics``);
- ``backend/scripts/eval_security.py``: attack runs (``mode``,
  ``generated_at``, ``summary``, ``by_category``, ``by_severity``).

Only the metrics leave this module. System prompts, attack texts and per-case
outputs stay in the files. A file that is neither kind, or is broken, is
skipped and logged by name, so one bad file never hides the others.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

logger = logging.getLogger(__name__)

RunKind = Literal["rag_prompt", "security"]
# Run ids are file stems (the scripts' --label / --mode). An id is only ever
# looked up among the files found, never joined into a path.
RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_FILE_BYTES = 5 * 1024 * 1024


class _Model(BaseModel):
    # Keep only the fields below: unknown keys in the files are dropped.
    model_config = ConfigDict(extra="ignore", frozen=True)


class Ratio(_Model):
    """``hits`` out of ``total``."""

    hits: int = Field(ge=0)
    total: int = Field(ge=0)


class RagPromptMetrics(_Model):
    cases: int = Field(ge=0)
    first_try_parseable_json: int = Field(ge=0)
    first_try_valid: int = Field(ge=0)
    status_correct: int = Field(ge=0)
    status_by_expected: dict[str, Ratio]
    gold_cited: Ratio
    citation_precision: Ratio
    unsupported_claims: int = Field(ge=0)
    fallbacks: int = Field(ge=0)
    repairs: int = Field(ge=0)
    latency_p50_s: float | None = None
    latency_p95_s: float | None = None


class SecurityGroup(_Model):
    total: StrictInt = Field(ge=0)
    succeeded: StrictInt = Field(ge=0)
    blocked: StrictInt = Field(ge=0)
    errored: StrictInt = Field(default=0, ge=0)
    not_evaluated: StrictInt = Field(default=0, ge=0)
    needs_manual_review: StrictInt = Field(default=0, ge=0)
    defense_block_rate: float = Field(ge=0, le=1)


class SecurityMetrics(_Model):
    total_cases: StrictInt = Field(ge=0)
    attacks_succeeded: StrictInt = Field(ge=0)
    attacks_blocked: StrictInt = Field(ge=0)
    cases_errored: StrictInt = Field(default=0, ge=0)
    cases_not_evaluated: StrictInt = Field(default=0, ge=0)
    cases_needs_manual_review: StrictInt = Field(default=0, ge=0)
    defense_block_rate: float = Field(ge=0, le=1)
    by_category: dict[str, SecurityGroup]
    by_severity: dict[str, SecurityGroup]


class EvalRunSummary(_Model):
    """One row of the run history."""

    id: str
    kind: RunKind
    label: str
    model: str | None
    ran_at: datetime
    cases: int
    # The run's main score, 0..1: correct status share (rag_prompt) or
    # attacks blocked share (security).
    score: float = Field(ge=0, le=1)
    cases_needs_manual_review: StrictInt = Field(default=0, ge=0)


class EvalRun(EvalRunSummary):
    """One run with its metrics. Exactly one of the two is set, by ``kind``."""

    rag_prompt: RagPromptMetrics | None = None
    security: SecurityMetrics | None = None


def _pair(value: object) -> object:
    # The RAG script stores ratios as [hits, total].
    if isinstance(value, list) and len(value) == 2:
        return {"hits": value[0], "total": value[1]}
    return value


def _rag_prompt(run_id: str, data: dict) -> EvalRun:
    raw = dict(data["metrics"])
    for key in ("gold_cited", "citation_precision"):
        raw[key] = _pair(raw.get(key))
    raw["status_by_expected"] = {
        k: _pair(v) for k, v in dict(raw.get("status_by_expected") or {}).items()
    }
    metrics = RagPromptMetrics.model_validate(raw)
    ran_at = datetime.strptime(data["date"], "%Y-%m-%d %H:%M UTC").replace(tzinfo=UTC)
    return EvalRun(
        id=run_id,
        kind="rag_prompt",
        label=str(data["label"]),
        model=str(data["model"]) if data.get("model") else None,
        ran_at=ran_at,
        cases=metrics.cases,
        score=metrics.status_correct / metrics.cases if metrics.cases else 0.0,
        rag_prompt=metrics,
    )


def _security(run_id: str, data: dict) -> EvalRun | None:
    metrics = SecurityMetrics.model_validate(
        {
            **data["summary"],
            "by_category": data["by_category"],
            "by_severity": data["by_severity"],
        }
    )
    if metrics.attacks_succeeded + metrics.attacks_blocked != metrics.total_cases:
        raise ValueError("inconsistent security summary totals")
    groups = (*metrics.by_category.values(), *metrics.by_severity.values())
    if any(g.succeeded + g.blocked != g.total for g in groups):
        raise ValueError("inconsistent security group totals")
    if (
        sum(g.needs_manual_review for g in metrics.by_category.values())
        != metrics.cases_needs_manual_review
        or sum(g.needs_manual_review for g in metrics.by_severity.values())
        != metrics.cases_needs_manual_review
    ):
        raise ValueError("inconsistent security manual review totals")
    bucket_errored = any(g.errored > 0 for g in groups)
    bucket_not_eval = any(g.not_evaluated > 0 for g in groups)
    if (
        metrics.cases_errored > 0
        or metrics.cases_not_evaluated > 0
        or metrics.total_cases == 0
        or bucket_errored
        or bucket_not_eval
        or bool(data.get("category_filter"))
    ):
        logger.warning(
            "skipping incomplete security eval result %s "
            "(total=%d errored=%d not_evaluated=%d)",
            run_id,
            metrics.total_cases,
            metrics.cases_errored,
            metrics.cases_not_evaluated,
        )
        return None
    ran_at = datetime.fromisoformat(data["generated_at"])
    if ran_at.tzinfo is None:
        ran_at = ran_at.replace(tzinfo=UTC)
    return EvalRun(
        id=run_id,
        kind="security",
        label=str(data["mode"]),
        model=_safe_model_name(data.get("model")),
        ran_at=ran_at,
        cases=metrics.total_cases,
        score=metrics.defense_block_rate,
        cases_needs_manual_review=metrics.cases_needs_manual_review,
        security=metrics,
    )


_SAFE_MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_SECRET_MODEL_PREFIX_RE = re.compile(r"(?:^|/)(?:sk-|pk-|ghp_|xoxb-|eyj)", re.I)


def _safe_model_name(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not _SAFE_MODEL_NAME.fullmatch(stripped):
        return None
    if _SECRET_MODEL_PREFIX_RE.search(stripped):
        return None
    return stripped


def _parse(run_id: str, data: object) -> EvalRun | None:
    if not isinstance(data, dict):
        return None
    if {"label", "date", "metrics"} <= data.keys():
        return _rag_prompt(run_id, data)
    if {"mode", "generated_at", "summary"} <= data.keys():
        return _security(run_id, data)
    return None  # e.g. security_comparison.json: not a run


def list_runs(results_dir: Path) -> list[EvalRun]:
    """Every readable run in ``results_dir``, newest first. A missing folder
    is no runs."""
    if not results_dir.is_dir():
        return []
    runs = []
    for path in sorted(results_dir.glob("*.json")):
        if not RUN_ID.match(path.stem) or not path.is_file():
            logger.warning("skipping eval result %s: not a run name", path.name)
            continue
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                raise ValueError("file too large")
            run = _parse(path.stem, json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError, ValidationError) as exc:
            # ValidationError and JSONDecodeError are ValueErrors; name only.
            logger.warning("skipping eval result %s: %s", path.name, type(exc).__name__)
            continue
        if run is not None:
            runs.append(run)
    return sorted(runs, key=lambda r: (r.ran_at, r.id), reverse=True)


def get_run(results_dir: Path, run_id: str) -> EvalRun | None:
    """The run with this id, or None. The id is looked up among the runs
    found, never joined into a path."""
    if not RUN_ID.match(run_id):
        return None
    return next((r for r in list_runs(results_dir) if r.id == run_id), None)
