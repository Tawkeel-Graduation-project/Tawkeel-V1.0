"""Answer quality with and without redaction (SCRUM-537).

Before client text goes to an external model, the outbound filter
(``build_default_outbound_filter``) replaces names, phone numbers, IDs, emails
and addresses with placeholders such as «[شخص_1]», and puts them back in the
answer. This script measures what that does to the legal chat's answers.

The default set, ``backend/data/eval/redaction_quality_set.jsonl``, is the 35
Law 14/2025 retrieval questions (#545) with a client's name and one other
identifier added to each (values from the SCRUM-535 set, all made up). Each
question goes through the chat's own chain (``answer_question``, chat
settings) three times, on the same retrieved articles:

- ``plain_a`` and ``plain_b``: no redaction. Two runs, because a model does not
  always give the same answer twice: how much they differ is the noise floor.
- ``redacted``: the outbound filter on, exactly as ``OpenAIProvider`` calls it.

All three use ``OpenAIProvider`` against a local Ollama model, so no client text
leaves the machine and only the filter differs. Each question is a client's
first message, so clarification is allowed only when really needed, as in the
chat (``--no-clarification`` turns it off). ``--min-score 0`` sends every
question to the model; with the chat's threshold, questions below it are
refused before the model is called, the same way in every mode. Placeholders
are kept in memory, with a throwaway key for each run when
``REDACTION_HMAC_KEY`` / ``REDACTION_ENCRYPTION_KEY`` are not set.

Reported per mode and between modes:

- **status:** answered / no source / needs clarification / failed;
- **right article cited:** a cited article of the question's law is in its
  gold list (not lawyer-checked);
- **same status** and **same cited articles** between two runs;
- **placeholders left** in the final answer (the client would see «[شخص_1]»);
- **prompt changed:** the filter changed what the model saw. Where it did not
  (an identifier it missed), the redacted run only measures noise;
- **identifiers sent:** a marked identifier that reached the model anyway;
- **law text hidden:** the filter also hid something inside the retrieved
  articles (they share the client's message), which can change the answer.

Answers are also written to a CSV for a blind human check.

Usage (from backend/, with .env loaded, the corpus loaded and Ollama running):
    uv run python scripts/eval_redaction_quality.py
    uv run python scripts/eval_redaction_quality.py --model qwen2.5:3b --limit 5
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import re
import secrets
import sys
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
for _path in (REPO_ROOT, BACKEND_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from services.llm.models import LLMMessage  # noqa: E402
from services.llm.redaction.labels import LABELS  # noqa: E402

DEFAULT_SET = BACKEND_DIR / "data" / "eval" / "redaction_quality_set.jsonl"
RESULTS_DIR = BACKEND_DIR / "data" / "eval" / "results"
DEFAULT_OUTPUT = RESULTS_DIR / "redaction_answer_quality.json"
DEFAULT_ANSWERS = RESULTS_DIR / "redaction_answer_quality_answers.csv"
DEFAULT_MODEL = "qwen2.5:3b"
MODES = ("plain_a", "plain_b", "redacted")
PAIRS = (("plain_a", "plain_b"), ("plain_a", "redacted"), ("plain_b", "redacted"))

# A placeholder the client would see: «[شخص_1]», also «شخص_1» or «[شخص 1]».
_LABEL_RE = "|".join(re.escape(entry.label) for entry in LABELS.values())
PLACEHOLDER_RE = re.compile(rf"\[?(?:{_LABEL_RE})[ _]?\d+\]?")


@dataclass
class ModeResult:
    status: str
    articles: list[str] = field(default_factory=list)
    text: str = ""
    placeholders_left: int = 0
    right_article: bool | None = None  # None: the question has no gold
    # Redacted mode only.
    prompt_changed: bool = False
    identifiers_sent: list[str] = field(default_factory=list)
    law_text_hidden: int = 0


def load_questions(path: Path, kinds: Sequence[str]) -> list[dict[str, Any]]:
    """Rows of a JSONL set; rows with a ``kind`` are kept only if it is listed."""
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            if "kind" not in row or row["kind"] in kinds:
                rows.append(row)
    return rows


ISSUING_SUFFIX = " (مواد الإصدار)"


def right_article(articles: Sequence[str], row: dict[str, Any]) -> bool | None:
    """Whether a cited article of the question's law is in its gold list."""
    gold = row.get("relevant_articles")
    if not gold:
        return None
    law = row.get("law")
    for cited in articles:
        source, _, number = cited.rpartition("|")
        if source.endswith(ISSUING_SUFFIX):
            source = source[: -len(ISSUING_SUFFIX)]
            number = f"issuing:{number}"
        if (law is None or source == law) and number in gold:
            return True
    return False


def outcome_status(outcome: Any) -> str:
    if not outcome.ok:
        return f"failed:{outcome.failure.value}"
    return str(outcome.answer.status.value)


def cited_articles(outcome: Any) -> list[str]:
    """«law name|article» for each citation, in order."""
    if not outcome.ok:
        return []
    return [f"{c.source_name}|{c.article_number}" for c in outcome.answer.citations]


def answer_text(outcome: Any) -> str:
    if not outcome.ok:
        return ""
    answer = outcome.answer
    if answer.claims:
        return "\n".join(claim.text for claim in answer.claims)
    return answer.clarification_question or ""


def count_placeholders(text: str) -> int:
    return len(PLACEHOLDER_RE.findall(text))


class SpyFilter:
    """Wraps the outbound filter and records what really went to the model."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.sent: list[list[LLMMessage]] = []
        self.changed = False

    def reset(self) -> None:
        self.sent = []
        self.changed = False

    def prepare(self, messages: list[LLMMessage]) -> Any:
        call = self._inner.prepare(messages)
        out = list(call.messages)
        self.sent.append(out)
        if [m.content for m in messages] != [m.content for m in out]:
            self.changed = True
        return call


def law_text_hidden(chunks: Iterable[Any], detector: Any) -> int:
    """How many spans the detector finds inside the retrieved articles."""
    return sum(len(detector.detect(chunk.text)) for chunk in chunks)


def identifiers_sent(
    spans: Iterable[dict[str, Any]], sent: list[list[LLMMessage]]
) -> list[str]:
    """Types of the marked identifiers whose exact text reached the model."""
    joined = "\n".join(m.content for call in sent for m in call)
    return sorted({s["type"] for s in spans if s["text"] and s["text"] in joined})


def failed(status: str) -> bool:
    """A provider or chain failure (timeout, 401, 429...), not an answer."""
    return status.startswith("failed:")


LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def require_local(api_base: str) -> None:
    """The plain modes send unredacted text: only to a model on this machine."""
    host = urlparse(api_base).hostname
    if host not in LOCAL_HOSTS:
        raise ValueError(
            f"{api_base} is not on this machine: the plain modes send "
            "unredacted text, so they only run against localhost."
        )


def compare(a: ModeResult, b: ModeResult) -> dict[str, Any]:
    both = a.status == "answered" and b.status == "answered"
    set_a, set_b = set(a.articles), set(b.articles)
    union = set_a | set_b
    return {
        # Two failures are not an agreement: not compared (None).
        "same_status": None
        if failed(a.status) or failed(b.status)
        else a.status == b.status,
        "both_answered": both,
        "same_articles": both and set_a == set_b,
        "jaccard": (len(set_a & set_b) / len(union)) if both and union else None,
    }


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(records)
    out: dict[str, Any] = {"questions": n, "modes": {}, "pairs": {}}
    for mode in MODES:
        results = [r["modes"][mode] for r in records]
        statuses: dict[str, int] = {}
        for res in results:
            statuses[res["status"]] = statuses.get(res["status"], 0) + 1
        graded = [r for r in results if r["right_article"] is not None]
        out["modes"][mode] = {
            "statuses": dict(sorted(statuses.items())),
            "answered": statuses.get("answered", 0),
            "failed": sum(1 for r in results if failed(r["status"])),
            "right_article": sum(1 for r in graded if r["right_article"]),
            "graded": len(graded),
            "answers_with_placeholders": sum(
                1 for r in results if r["placeholders_left"]
            ),
        }
    red = [r["modes"]["redacted"] for r in records]
    out["modes"]["redacted"]["questions_with_prompt_changed"] = sum(
        1 for r in red if r["prompt_changed"]
    )
    out["modes"]["redacted"]["questions_with_identifiers_sent"] = sum(
        1 for r in red if r["identifiers_sent"]
    )
    out["modes"]["redacted"]["questions_with_law_text_hidden"] = sum(
        1 for r in red if r["law_text_hidden"]
    )
    changed = [r for r in records if r["modes"]["redacted"]["prompt_changed"]]
    out["prompt_changed_only"] = {
        "questions": len(changed),
        **{
            mode: sum(1 for r in changed if r["modes"][mode]["right_article"])
            for mode in MODES
        },
        # Failed calls have right_article None: they are not graded.
        "graded": {
            mode: sum(
                1 for r in changed if r["modes"][mode]["right_article"] is not None
            )
            for mode in MODES
        },
    }
    for a, b in PAIRS:
        rows = [r["pairs"][f"{a}~{b}"] for r in records]
        both = [x for x in rows if x["both_answered"]]
        jac = [x["jaccard"] for x in both if x["jaccard"] is not None]
        out["pairs"][f"{a}~{b}"] = {
            "same_status": sum(1 for x in rows if x["same_status"]),
            "compared": sum(1 for x in rows if x["same_status"] is not None),
            "both_answered": len(both),
            "same_articles": sum(1 for x in both if x["same_articles"]),
            "mean_jaccard": round(sum(jac) / len(jac), 3) if jac else None,
        }
    return out


async def run(args: argparse.Namespace) -> dict[str, Any]:
    """Runs the three modes; the outbound filter and environment are restored."""
    from services.llm.outbound import get_outbound_filter, register_outbound_filter

    set_env: list[str] = []
    for name in ("REDACTION_HMAC_KEY", "REDACTION_ENCRYPTION_KEY"):
        if not os.environ.get(name):
            os.environ[name] = secrets.token_urlsafe(48)  # this run only
            set_env.append(name)
    previous_filter = get_outbound_filter()
    try:
        return await _run(args, previous_filter)
    finally:
        register_outbound_filter(previous_filter)
        for name in set_env:
            os.environ.pop(name, None)


async def _run(args: argparse.Namespace, previous_filter: Any) -> dict[str, Any]:
    from services.llm.outbound import register_outbound_filter
    from services.llm.providers.openai import OpenAIProvider
    from services.llm.redaction.detector_rules import RuleBasedDetector
    from services.llm.redaction.outbound_filter import build_default_outbound_filter
    from services.llm.redaction.scope import in_redaction_scope
    from services.llm.redaction.store import InMemoryPlaceholderStore
    from services.rag.chain import answer_question
    from services.rag.chat import RagSettings
    from services.rag.embedder import DEFAULT_API_BASE, OllamaEmbedder
    from services.rag.retrieval import PgVectorRetriever
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.core.config import get_settings

    settings = get_settings()
    rag = RagSettings.for_chat(settings)
    allow_clarification = not args.no_clarification
    min_score = rag.min_score if args.min_score is None else args.min_score
    api_base = args.api_base or settings.llm_api_base or DEFAULT_API_BASE
    require_local(api_base)  # before any unredacted provider exists
    embedder = OllamaEmbedder(
        model=settings.embedding_model,
        api_base=settings.embedding_api_base
        or settings.llm_api_base
        or DEFAULT_API_BASE,
        timeout=settings.llm_timeout_seconds,
    )
    spy = SpyFilter(build_default_outbound_filter(store=InMemoryPlaceholderStore()))
    detector = RuleBasedDetector()

    def provider(allow_unredacted: bool) -> OpenAIProvider:
        # Same class and settings for every mode: only the filter differs.
        return OpenAIProvider(
            model_name=args.model,
            api_key="local-ollama",  # Ollama ignores it; OpenAIProvider needs one
            api_base=api_base,
            timeout=args.timeout,
            total_deadline=args.timeout,
            max_attempts=1,
            allow_unredacted=allow_unredacted,
        )

    questions = load_questions(args.set, args.kinds)[args.offset :]
    questions = questions[: args.limit or None]
    url = settings.database_url.replace("postgresql://", "postgresql+psycopg://", 1)
    records: list[dict[str, Any]] = []
    engine = None
    try:
        plain = provider(allow_unredacted=True)
        register_outbound_filter(spy)
        redacted = provider(allow_unredacted=False)
        providers = {"plain_a": plain, "plain_b": plain, "redacted": redacted}
        # pre_ping: a slow model call can outlast an idle connection.
        engine = create_engine(url, pool_pre_ping=True)
        with Session(engine) as session:
            retriever = PgVectorRetriever(session)
            for number, row in enumerate(questions, start=1):
                modes: dict[str, ModeResult] = {}
                for mode in MODES:
                    spy.reset()
                    # A failed query leaves the session unusable until rollback.
                    session.rollback()
                    register_outbound_filter(spy if mode == "redacted" else None)
                    seen: list[Any] = []
                    outcome = await in_redaction_scope(
                        "conversation",
                        uuid.uuid4(),
                        answer_question(
                            row["text"],
                            embedder=embedder,
                            retriever=retriever,
                            provider=providers[mode],
                            top_k=rag.top_k,
                            max_distance=rag.max_distance,
                            min_score=min_score,
                            repair=rag.repair,
                            max_claims=rag.max_claims,
                            source_chars=rag.source_chars,
                            allow_clarification=allow_clarification,
                            on_sources=lambda found: seen.extend(c for c, _ in found),
                        ),
                    )
                    text = answer_text(outcome)
                    result = ModeResult(
                        status=outcome_status(outcome),
                        articles=cited_articles(outcome),
                        text=text,
                        placeholders_left=count_placeholders(text),
                    )
                    # A failed call is not a wrong answer: not graded.
                    result.right_article = (
                        right_article(result.articles, row) if outcome.ok else None
                    )
                    if mode == "redacted":
                        result.prompt_changed = spy.changed
                        result.identifiers_sent = identifiers_sent(
                            row["spans"], spy.sent
                        )
                        result.law_text_hidden = law_text_hidden(seen, detector)
                    modes[mode] = result
                    print(
                        f"[{number}/{len(questions)}] {row['id']} {mode}: "
                        f"{result.status}",
                        flush=True,
                    )
                records.append(
                    {
                        "id": row["id"],
                        "base_id": row.get("base_id"),
                        "gold": row.get("relevant_articles"),
                        "identifier_types": sorted({s["type"] for s in row["spans"]}),
                        "modes": {m: asdict(r) for m, r in modes.items()},
                        "pairs": {
                            f"{a}~{b}": compare(modes[a], modes[b]) for a, b in PAIRS
                        },
                    }
                )
    finally:
        register_outbound_filter(previous_filter)
        if engine is not None:
            engine.dispose()
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "model": args.model,
        "set": args.set.name,
        "kinds": list(args.kinds),
        "chat_settings": {
            "top_k": rag.top_k,
            "repair": rag.repair,
            "max_claims": rag.max_claims,
            "source_chars": rag.source_chars,
            "allow_clarification": allow_clarification,
            "min_score": min_score,
        },
        "summary": summarize(records),
        "questions": records,
    }


def write_answers_csv(report: dict[str, Any], path: Path) -> None:
    """One row per question: a plain and the redacted answer, for a human check."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "id",
                "gold",
                "plain_status",
                "plain_answer",
                "redacted_status",
                "redacted_answer",
                "label",
                "note",
            ]
        )
        for q in report["questions"]:
            a, r = q["modes"]["plain_a"], q["modes"]["redacted"]
            writer.writerow(
                [
                    q["id"],
                    " ".join(q.get("gold") or []),
                    a["status"],
                    a["text"],
                    r["status"],
                    r["text"],
                    "",
                    "",
                ]
            )


def print_summary(summary: dict[str, Any]) -> None:
    n = summary["questions"]
    print(f"\nQuestions: {n}")
    for mode, data in summary["modes"].items():
        extra = ""
        if mode == "redacted":
            extra = (
                f", prompt changed: {data['questions_with_prompt_changed']}"
                f", identifiers sent: {data['questions_with_identifiers_sent']}"
                f", law text hidden: {data['questions_with_law_text_hidden']}"
            )
        print(
            f"{mode}: answered {data['answered']}/{n}, right article "
            f"{data['right_article']}/{data['graded']}, "
            f"placeholders left: {data['answers_with_placeholders']}{extra}  "
            f"{data['statuses']}"
        )
    only = summary["prompt_changed_only"]
    print(
        f"Where the filter changed the prompt ({only['questions']}): right article "
        + ", ".join(f"{m} {only[m]}" for m in MODES)
    )
    for pair, data in summary["pairs"].items():
        print(
            f"{pair}: same status {data['same_status']}/{n}, same articles "
            f"{data['same_articles']}/{data['both_answered']}, "
            f"mean Jaccard {data['mean_jaccard']}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--set", type=Path, default=DEFAULT_SET)
    parser.add_argument("--kinds", nargs="+", default=["chat_question"])
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--api-base", default=None)
    parser.add_argument("--timeout", type=float, default=600.0)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument(
        "--offset", type=int, default=0, help="skip this many questions first"
    )
    parser.add_argument("--no-clarification", action="store_true")
    parser.add_argument(
        "--min-score",
        type=float,
        default=None,
        help="override RETRIEVAL_MIN_SCORE; 0 always sends the top articles",
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--answers", type=Path, default=DEFAULT_ANSWERS)
    args = parser.parse_args(argv)
    try:
        report = asyncio.run(run(args))
    except Exception as exc:  # setup errors: say what failed, not a traceback
        print(f"Run failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    write_answers_csv(report, args.answers)
    print_summary(report["summary"])
    print(f"\nWrote {args.output} and {args.answers}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
