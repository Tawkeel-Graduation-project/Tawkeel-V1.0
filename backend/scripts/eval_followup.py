"""Follow-up retrieval with and without the rewrite (SCRUM-574).

Runs the 22 chats of ``backend/data/eval/followup_test_set.jsonl`` against the
chat's embedder and ``legal_chunks``. For each follow-up, three queries are
searched, as ``docs/followup-test-set.md`` describes:

1. ``alone``: the follow-up as the client wrote it (the chat before SCRUM-573);
2. ``rewrite``: the query ``rewrite_followup`` produces (SCRUM-573);
3. ``joined``: the earlier question joined with the follow-up (its fallback).

Two views are scored for each query, overall and by category:

- Law 14/2025 only: the nearest 5 chunks of that law, filtered in SQL and
  searched exactly (no approximate index), so another law in the database does
  not change it. Reported as gold in the top 3 and top 5. This measures the
  query, not the chat.
- ``chat``: what the chat reads: a separate search for its top
  ``RAG_CHAT_TOP_K`` from every loaded law, made the way the chat makes it,
  refused below ``RETRIEVAL_MIN_SCORE`` and cut at ``RAG_MAX_DISTANCE``, as
  ``answer_from_sources`` does.

Also whether ``looks_like_followup`` agrees with ``expected_followup``, and
how each rewrite was made (model, or the joined fallback). The rewrite
timeout defaults to the chat's ``RAG_FOLLOWUP_TIMEOUT_SECONDS``.
The run stops if Law 14/2025 is not loaded.

Needs SCRUM-573 (``services/rag/followup.py``); the scoring below does not.

Usage (from backend/, with .env loaded, Law 14/2025 loaded and Ollama running):
    uv run python scripts/eval_followup.py --model qwen2.5:7b
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import time
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
for _path in (REPO_ROOT, BACKEND_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

DEFAULT_SET = BACKEND_DIR / "data" / "eval" / "followup_test_set.jsonl"
DEFAULT_OUTPUT = BACKEND_DIR / "data" / "eval" / "results" / "followup_retrieval.json"
LAW = "قانون العمل رقم 14 لسنة 2025"
ISSUING_SUFFIX = " (مواد الإصدار)"
QUERIES = ("alone", "rewrite", "joined")
TOP_K = 5
CHAT_TOP_K = 3


def load_cases(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def gold_keys(case: dict[str, Any]) -> set[tuple[str, str]]:
    """(source_name, article) pairs that answer the follow-up."""
    keys = set()
    for gold in case["gold"]:
        source = LAW + ISSUING_SUFFIX if gold["part"] == "promulgation" else LAW
        keys.add((source, str(gold["article"])))
    return keys


def missing_gold(
    cases: Iterable[dict[str, Any]], loaded: Iterable[tuple[str, str]]
) -> list[tuple[str, str]]:
    """Gold (source_name, article) pairs with no embedded chunk, sorted.

    A partly loaded law would turn missing gold articles into retrieval
    misses, so the run stops before scoring if any are missing.
    """
    have = {(source, str(article)) for source, article in loaded}
    wanted = set().union(*(gold_keys(case) for case in cases))
    return sorted(wanted - have)


def law_search(session: Any, vector: Sequence[float], *, limit: int = TOP_K) -> list:
    """The nearest Law 14/2025 chunks, as ``(chunk, cosine_distance)``.

    Filtered in SQL, so other laws can't crowd it out, and with the index scan
    off for this transaction, so the HNSW index (about 40 rows by default)
    doesn't cut it short. The caller rolls back afterwards.
    """
    from sqlalchemy import select, text

    from app.db.models import LegalChunk

    distance = LegalChunk.embedding.cosine_distance(list(vector))
    session.execute(text("SET LOCAL enable_indexscan = off"))
    statement = (
        select(LegalChunk, distance.label("cosine_distance"))
        .where(
            LegalChunk.embedding.is_not(None),
            LegalChunk.source_name.in_((LAW, LAW + ISSUING_SUFFIX)),
        )
        .order_by(distance)
        .limit(limit)
    )
    return [(chunk, float(score)) for chunk, score in session.execute(statement)]


def law_articles(chunks: Iterable[Any], top_k: int = TOP_K) -> list[tuple[str, str]]:
    """The first ``top_k`` Law 14/2025 chunks as (source_name, article)."""
    kept = []
    for item in chunks:
        chunk = item[0] if isinstance(item, tuple) else item
        if chunk.source_name in (LAW, LAW + ISSUING_SUFFIX):
            kept.append((chunk.source_name, str(chunk.article_number)))
        if len(kept) == top_k:
            break
    return kept


def chat_view(
    results: Sequence[tuple[Any, float]],
    gold: set[tuple[str, str]],
    *,
    top_k: int,
    min_score: float,
    max_distance: float | None,
) -> dict[str, Any]:
    """What the chat reads: its top ``top_k`` from every loaded law.

    Like ``answer_from_sources``, it refuses when the best similarity
    (1 - nearest distance) is below ``min_score`` and drops chunks farther
    than ``max_distance``. ``rank`` is None when refused or gold is absent.
    """
    top = list(results)[:top_k]
    distances = [d for _, d in top if _usable(d)]
    best = 1.0 - min(distances) if distances else None
    refused = best is None or best < min_score
    kept = [
        (c.source_name, str(c.article_number))
        for c, d in top
        if max_distance is None or (_usable(d) and d <= max_distance)
    ]
    # The chat also refuses when the distance cut leaves no source.
    refused = refused or not kept
    return {
        "found": [f"{s}|{a}" for s, a in kept],
        "best_score": None if best is None else round(best, 4),
        "refused": refused,
        "rank": None if refused else rank_of_gold(kept, gold),
    }


def _usable(distance: Any) -> bool:
    """A real, finite number, as the chain checks before using a distance."""
    return (
        isinstance(distance, (int, float))
        and not isinstance(distance, bool)
        and math.isfinite(distance)
    )


class ReasonRecorder:
    """Wraps the rewrite model to record why a rewrite fell back to joined.

    ``rewrite_followup`` returns the joined query on a timeout, on an error,
    and when ``clean_rewrite`` rejects the model's text, without saying which.
    ``asyncio.wait_for`` cancels the call on a timeout, so it ends here as a
    ``CancelledError``.

    The model call runs in a thread (``asyncio.to_thread``), which a timeout
    can't stop: the request to Ollama goes on. So the call runs as its own task,
    and ``finish_abandoned`` waits for it before the next case, so no case
    competes with the previous one's leftover request.
    """

    def __init__(self, provider: Any) -> None:
        self._provider = provider
        self.outcome: str | None = None
        # How a timed-out call ended later: None (an answer), "http_timeout",
        # or "error:<type>" (a 500, out of memory, ...).
        self.abandoned_error: str | None = None
        self._call: asyncio.Task[Any] | None = None
        self._started = 0.0

    async def agenerate(self, *args: Any, **kwargs: Any) -> Any:
        self._started = time.perf_counter()
        self._call = asyncio.ensure_future(self._provider.agenerate(*args, **kwargs))
        try:
            # shield: the timeout cancels the wait, not the call itself.
            response = await asyncio.shield(self._call)
        except asyncio.CancelledError:
            self.outcome = "timeout"
            raise
        except Exception as exc:
            self.outcome = f"error:{type(exc).__name__}"
            raise
        self.outcome = "rejected"  # stays only if the result is the fallback
        return response

    async def finish_abandoned(self) -> float | None:
        """Waits for a timed-out call; returns how long it took in all (s)."""
        from services.llm.exceptions import ProviderTimeoutError

        call, self._call = self._call, None
        self.abandoned_error = None
        if call is None or self.outcome != "timeout":
            return None
        try:
            await call
        except ProviderTimeoutError:  # slow, not broken: only a label
            self.abandoned_error = "http_timeout"
        except Exception as exc:  # the model call failed: the case fails
            self.abandoned_error = f"error:{type(exc).__name__}"
        return round(time.perf_counter() - self._started, 1)


def fallback_reason(method: str, outcome: str | None) -> str | None:
    """Why ``method`` is the joined fallback: timeout, error:<type>, rejected."""
    if method != "joined":
        return None
    return outcome or "not_called"


def model_errors(records: Sequence[dict[str, Any]]) -> list[str]:
    """Cases whose rewrite fell back because the model call failed.

    ``rewrite_followup`` turns any model error (a 429, a 500, a refused key)
    into the joined query, so such a case looks scored but measured nothing
    about the rewrite. They count as failed: the run goes to ``.partial.json``.
    A timeout or a rejected rewrite is a real result and still counts, unless
    the timed-out call then ended in an error (``abandoned_error``): the model
    was broken, not slow. A late HTTP timeout is only slow.
    """
    return [
        r["id"]
        for r in records
        if str(r.get("fallback_reason") or "").startswith("error:")
        or str(r.get("abandoned_error") or "").startswith("error:")
    ]


def rank_of_gold(
    found: Sequence[tuple[str, str]], gold: set[tuple[str, str]]
) -> int | None:
    """1-based rank of the first gold article, or None."""
    for rank, key in enumerate(found, start=1):
        if key in gold:
            return rank
    return None


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    def rates(rows: list[dict[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {"cases": len(rows)}
        for query in QUERIES:
            ranks = [r["queries"][query]["rank"] for r in rows]
            out[query] = {
                f"hit_at_{CHAT_TOP_K}": sum(1 for x in ranks if x and x <= CHAT_TOP_K),
                f"hit_at_{TOP_K}": sum(1 for x in ranks if x),
                "chat_hit": sum(1 for r in rows if r["queries"][query]["chat"]["rank"]),
                "chat_refused": sum(
                    1 for r in rows if r["queries"][query]["chat"]["refused"]
                ),
            }
        return out

    categories = sorted({r["category"] for r in records})
    methods: dict[str, int] = {}
    for r in records:
        methods[r["rewrite_method"]] = methods.get(r["rewrite_method"], 0) + 1
    reasons: dict[str, int] = {}
    for r in records:
        if r.get("fallback_reason"):
            reasons[r["fallback_reason"]] = reasons.get(r["fallback_reason"], 0) + 1
    standalone = [r for r in records if r["category"] == "standalone"]
    return {
        "overall": rates(records),
        "by_category": {
            c: rates([r for r in records if r["category"] == c]) for c in categories
        },
        "detector_agrees": sum(1 for r in records if r["detector_agrees"]),
        "rewrite_methods": dict(sorted(methods.items())),
        "fallback_reasons": dict(sorted(reasons.items())),
        "standalone_unchanged": sum(
            1 for r in standalone if r["queries"]["rewrite"]["query"] == r["followup"]
        ),
        "standalone_cases": len(standalone),
    }


def provider_key(api_base: str, settings: Any) -> str | None:
    """``LLM_API_KEY`` only for the app's own model address, never another."""
    key = getattr(settings, "llm_api_key", None)
    if key is None or api_base.rstrip("/") != (settings.llm_api_base or "").rstrip("/"):
        return None
    return key.get_secret_value()


async def run(args: argparse.Namespace) -> dict[str, Any]:
    from services.llm.models import LLMMessage, LLMParameters, MessageRole
    from services.llm.outbound import get_outbound_filter, register_outbound_filter
    from services.llm.providers.local import LocalLLMProvider
    from services.llm.redaction.outbound_filter import build_default_outbound_filter
    from services.llm.redaction.store import InMemoryPlaceholderStore
    from services.rag.chain import MAX_QUESTION_CHARS
    from services.rag.embedder import (
        DEFAULT_API_BASE,
        build_embedder,
        uses_openai_embeddings,
    )
    from services.rag.followup import (
        Turn,
        joined_query,
        looks_like_followup,
        rewrite_followup,
    )
    from services.rag.retrieval import PgVectorRetriever
    from sqlalchemy import create_engine, func, select
    from sqlalchemy.orm import Session

    from app.core.config import get_settings
    from app.db.models import LegalChunk

    settings = get_settings()
    if args.timeout is None:
        args.timeout = settings.rag_followup_timeout_seconds
    previous_filter = get_outbound_filter()
    if uses_openai_embeddings(settings):
        # As the chat and measure_retrieval do: questions are redacted first.
        register_outbound_filter(
            build_default_outbound_filter(store=InMemoryPlaceholderStore())
        )
    # The embedder the chat uses (EMBEDDING_PROVIDER), not always Ollama.
    embedder = build_embedder(settings)
    api_base = args.api_base or settings.llm_api_base or DEFAULT_API_BASE
    model = LocalLLMProvider(
        model_name=args.model,
        api_base=api_base,
        api_key=provider_key(api_base, settings),
        # The HTTP timeout is the chat's, as in the app (longer if --timeout
        # is); rewrite_followup still cuts each rewrite at args.timeout.
        timeout=max(settings.llm_timeout_seconds, args.timeout),
    )
    provider = ReasonRecorder(model)
    # One untimed call first, so no rewrite pays for loading the model.
    started = time.perf_counter()
    await model.agenerate(
        [LLMMessage(role=MessageRole.USER, content="مرحبا")],
        LLMParameters(temperature=0.0, max_tokens=1),
    )
    warm_up_seconds = round(time.perf_counter() - started, 1)
    print(f"Model warmed up in {warm_up_seconds} s", flush=True)
    url = settings.database_url.replace("postgresql://", "postgresql+psycopg://", 1)
    engine = create_engine(url, pool_pre_ping=True)
    records: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    laws_loaded: list[str] = []
    try:
        with Session(engine) as session:
            body = session.scalar(
                select(func.count(LegalChunk.id)).where(
                    LegalChunk.source_name == LAW, LegalChunk.embedding.is_not(None)
                )
            )
            if not body:
                raise RuntimeError(f"No embedded chunks for {LAW}: load it first.")
            cases = load_cases(args.set)
            loaded = session.execute(
                select(LegalChunk.source_name, LegalChunk.article_number)
                .where(
                    LegalChunk.source_name.in_([LAW, LAW + ISSUING_SUFFIX]),
                    LegalChunk.embedding.is_not(None),
                )
                .distinct()
            ).all()
            missing = missing_gold(cases, loaded)
            if missing:
                raise RuntimeError(
                    "Gold articles with no embedded chunk (finish the load first): "
                    f"{missing}"
                )
            laws_loaded = sorted(
                session.scalars(select(LegalChunk.source_name).distinct())
            )
            retriever = PgVectorRetriever(session)
            for case in cases:
                # One failing case (embedder or database timeout) is recorded
                # and the run goes on, so the cases already scored are kept.
                try:
                    history = [Turn(t["sender"], t["content"]) for t in case["turns"]]
                    followup = case["followup"]
                    provider.outcome = None
                    result = await rewrite_followup(
                        followup,
                        history,
                        provider=provider,
                        timeout_seconds=args.timeout,
                        max_chars=MAX_QUESTION_CHARS,
                    )
                    # A timed-out rewrite keeps running; let it end first.
                    abandoned_seconds = await provider.finish_abandoned()
                    texts = {
                        "alone": followup,
                        "rewrite": result.query,
                        "joined": joined_query(followup, history, MAX_QUESTION_CHARS),
                    }
                    gold = gold_keys(case)
                    queries = {}
                    for name, text in texts.items():
                        session.rollback()
                        vector = await embedder.embed_query(text)
                        # The chat's own search: its top k, nothing more.
                        chat_results = await retriever.retrieve(
                            vector, limit=settings.rag_chat_top_k
                        )
                        found = law_articles(
                            await asyncio.to_thread(law_search, session, vector)
                        )
                        session.rollback()  # ends SET LOCAL
                        if len(found) < TOP_K:
                            print(
                                f"[!] {case['id']} {name}: only {len(found)} "
                                f"Law 14/2025 chunks came back",
                                flush=True,
                            )
                        queries[name] = {
                            "query": text,
                            "found": [a for _, a in found],
                            "rank": rank_of_gold(found, gold),
                            "chat": chat_view(
                                chat_results,
                                gold,
                                top_k=settings.rag_chat_top_k,
                                min_score=settings.retrieval_min_score,
                                max_distance=settings.rag_max_distance,
                            ),
                        }
                    # Close the read transaction before the next model call:
                    # a long call can outlast an idle connection.
                    session.rollback()
                    detected = looks_like_followup(followup)
                    records.append(
                        {
                            "id": case["id"],
                            "category": case["category"],
                            "followup": followup,
                            "gold": sorted(a for _, a in gold),
                            "rewrite_method": str(result.method),
                            "fallback_reason": fallback_reason(
                                str(result.method), provider.outcome
                            ),
                            "abandoned_rewrite_seconds": abandoned_seconds,
                            "abandoned_error": provider.abandoned_error,
                            "detector_agrees": detected == case["expected_followup"],
                            "queries": queries,
                        }
                    )
                    ranks = " ".join(
                        f"{q}={queries[q]['rank']}/chat={queries[q]['chat']['rank']}"
                        for q in QUERIES
                    )
                    print(
                        f"{case['id']} {case['category']}: {ranks} ({result.method})",
                        flush=True,
                    )
                except Exception as exc:
                    session.rollback()
                    errors.append(
                        {"id": case["id"], "error": f"{type(exc).__name__}: {exc}"}
                    )
                    print(
                        f"{case['id']} failed: {type(exc).__name__}: {exc}", flush=True
                    )
    finally:
        engine.dispose()
        register_outbound_filter(previous_filter)
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "model": args.model,
        "rewrite_timeout_seconds": args.timeout,
        "http_timeout_seconds": max(settings.llm_timeout_seconds, args.timeout),
        "warm_up_seconds": warm_up_seconds,
        "embedding_model": getattr(embedder, "model", settings.embedding_model),
        "chat_settings": {
            "top_k": settings.rag_chat_top_k,
            "min_score": settings.retrieval_min_score,
            "max_distance": settings.rag_max_distance,
        },
        "laws_loaded": laws_loaded,
        "summary": {
            **summarize(records),
            "failed": len(errors) + len(model_errors(records)),
            "model_errors": model_errors(records),
        },
        "errors": errors,
        "cases": records,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--set", type=Path, default=DEFAULT_SET)
    parser.add_argument("--model", default="qwen2.5:7b")
    parser.add_argument("--api-base", default=None)
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="rewrite timeout (default: the chat's RAG_FOLLOWUP_TIMEOUT_SECONDS)",
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    try:
        report = asyncio.run(run(args))
    except Exception as exc:  # setup errors: one line, no traceback
        print(f"Run failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return write_report(report, args.output)


def write_report(report: dict[str, Any], output: Path) -> int:
    """Writes a complete run to ``output``; a partial one next to it.

    A run with failed cases never replaces the results file: it goes to
    ``<name>.partial.json`` and the exit code is 1.
    """
    failed = report["summary"]["failed"]
    if not report["cases"]:
        print(
            f"Run failed: no case was scored ({failed} failed); "
            f"{output} was not changed.",
            file=sys.stderr,
        )
        return 1
    target = output.with_suffix(".partial.json") if failed else output
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    if failed:
        print(
            f"{failed} case(s) failed: partial results in {target}; "
            f"{output} was not changed.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
