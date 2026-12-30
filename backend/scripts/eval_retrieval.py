"""Retrieval evaluation script and Hit@5 baseline calculation (SCRUM-424).

Computes Hit@1, Hit@3, Hit@5 and MRR over a target question evaluation set.
Supports both all questions and lawyer-verified subsets. Embedder and
retriever are fully injectable to allow testing without live DB dependencies.

A question may name its law (``"law": "قانون العمل رقم 14 لسنة 2025"``): then
only chunks from that law count, and its issuing articles (مواد الإصدار) are
written ``"issuing:1"``, so they never match body article 1 (SCRUM-583). A
question that names no law (the original set) is a Law 12/2003 question.

Only chunks of the question's law are scored: the search fetches
``FETCH_FACTOR`` times more chunks and keeps the first ``top_k`` from that
law, so another law in the same database cannot push the right article out of
the top 5. Before a live run, the law's own articles (not only its issuing
articles) must be in the database, or the run stops. The Law 14/2025 set
needs the loader from SCRUM-582 (#540), which stores those law names.

A live run also scores what the chat reads (SCRUM-510): its top
``RAG_CHAT_TOP_K`` chunks from every loaded law, refused when the best score is
below ``RETRIEVAL_MIN_SCORE``. With several laws loaded, this shows when
another law takes the chat's places, which the per-law Hit@k hides.

The chat shortens long articles (``focus_text``), so finding the article is not
enough. A question may give ``answer_text``: words of its article that hold the
answer. Then the chat view also says whether they are in the shortened text.

Usage (from backend/):
    uv run python scripts/eval_retrieval.py
    uv run python scripts/eval_retrieval.py \
        --dataset data/eval/retrieval_eval_set_law14_2025.jsonl
    uv run python scripts/eval_retrieval.py --verified-only  # *_verified.json
    uv run python scripts/eval_retrieval.py --output data/eval/results/custom.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, Sequence

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
for path in (REPO_ROOT, BACKEND_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

DEFAULT_EVAL_SET = BACKEND_DIR / "data" / "eval" / "retrieval_eval_set.jsonl"
DEFAULT_OUTPUT = BACKEND_DIR / "data" / "eval" / "results" / "retrieval_baseline.json"

ARTICLE_REGEX = re.compile(r"\b(\d+)\b")
# «18 مكررا», «18 مكررا ثانيا» (18 bis, 18 ter): articles of their own, not 18.
BIS_REGEX = re.compile(r"\b\d+\s+مكرر[اًة]*(?:\s+(ثاني|ثالث|رابع|خامس))?")
ISSUING_PREFIX = "issuing:"
# Added after a law's name for its issuing articles, for the Gazette records
# in data/laws/ (scripts/load_corpus.py, SCRUM-582).
ISSUING_SUFFIX = " (مواد الإصدار)"
# The law of a question that names none: the original set (SCRUM-423).
DEFAULT_LAW = "قانون العمل رقم 12 لسنة 2003"
# How many more chunks to fetch than are scored, before keeping one law's.
FETCH_FACTOR = 10
_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def normalize_law_name(name: str) -> str:
    """Western digits and single spaces, so «رقم ١٤» and «رقم 14» compare equal."""
    return " ".join(name.translate(_ARABIC_DIGITS).split())


def normalize_article_number(article: object) -> str | None:
    """Extract standard numeric article string (e.g. '12' from 'المادة 12').

    ``"issuing:1"`` keeps its prefix, so issuing article 1 stays apart from
    body article 1. «18 مكررا ثانيا» keeps its suffix («18 مكرر ثاني»), so an added
    article never counts as the article it was added after.
    """
    if article is None:
        return None
    text = str(article).strip()
    prefix = ""
    if text.startswith(ISSUING_PREFIX):
        prefix, text = ISSUING_PREFIX, text[len(ISSUING_PREFIX) :]
    match = ARTICLE_REGEX.search(text)
    if match:
        number = prefix + str(int(match.group(1)))
        if bis := BIS_REGEX.search(text):
            number += " مكرر" + (f" {bis.group(1)}" if bis.group(1) else "")
        return number
    return prefix + text if text else None


def calculate_hit_at_k(
    retrieved_articles: Sequence[str | None],
    relevant_articles: Sequence[str | None],
    k: int,
) -> bool:
    """Return True if at least one relevant article appears in top k results."""
    norm_relevant = {
        norm
        for a in relevant_articles
        if (norm := normalize_article_number(a)) is not None
    }
    if not norm_relevant:
        return False
    for a in retrieved_articles[:k]:
        norm = normalize_article_number(a)
        if norm is not None and norm in norm_relevant:
            return True
    return False


def calculate_reciprocal_rank(
    retrieved_articles: Sequence[str | None],
    relevant_articles: Sequence[str | None],
    k: int = 5,
) -> float:
    """Return 1 / rank of the first relevant article within top k, or 0.0."""
    norm_relevant = {
        norm
        for a in relevant_articles
        if (norm := normalize_article_number(a)) is not None
    }
    if not norm_relevant:
        return 0.0
    for idx, a in enumerate(retrieved_articles[:k]):
        norm = normalize_article_number(a)
        if norm is not None and norm in norm_relevant:
            return 1.0 / (idx + 1)
    return 0.0


class QueryEmbedderProtocol(Protocol):
    async def embed_query(self, text: str) -> list[float]: ...


class RetrieverProtocol(Protocol):
    async def retrieve(self, query_or_embedding: Any, *, limit: int) -> list[Any]: ...


def chunk_source(chunk_item: Any) -> str | None:
    """The chunk's ``source_name``, or None for a plain value with no source."""
    if isinstance(chunk_item, tuple) and chunk_item:
        chunk_item = chunk_item[0]
    if hasattr(chunk_item, "source_name"):
        return chunk_item.source_name or ""
    if isinstance(chunk_item, dict):
        return chunk_item.get("source_name") or ""
    return None


def is_from_law(chunk_item: Any, law: str) -> bool:
    """Whether the chunk is that law's body or issuing article.

    A plain value with no source is kept: it cannot be told apart.
    """
    source = chunk_source(chunk_item)
    if source is None:
        return True
    got, wanted = normalize_law_name(source), normalize_law_name(law)
    return got in (wanted, normalize_law_name(wanted + ISSUING_SUFFIX))


def extract_article_from_chunk(chunk_item: Any, law: str | None = None) -> str | None:
    """Extract article number from chunk row, tuple, or dict.

    Without ``law`` (the Law 12/2003 set), scoring is unchanged: digits only.

    With ``law``, only a chunk whose source is exactly that law, or that law
    plus « (مواد الإصدار)», counts (digits and spaces normalised). An issuing
    chunk returns ``"issuing:<n>"``. A plain value with no source returns None.
    """
    if isinstance(chunk_item, tuple) and chunk_item:
        chunk_item = chunk_item[0]
    if hasattr(chunk_item, "article_number"):
        number = chunk_item.article_number
        source = getattr(chunk_item, "source_name", None) or ""
    elif isinstance(chunk_item, dict):
        number = chunk_item.get("article_number")
        source = chunk_item.get("source_name") or ""
    else:
        return None if law else normalize_article_number(chunk_item)
    if not law:
        return normalize_article_number(number)
    wanted, got = normalize_law_name(law), normalize_law_name(source)
    if got == normalize_law_name(wanted + ISSUING_SUFFIX) and number is not None:
        return normalize_article_number(ISSUING_PREFIX + str(number))
    if got == wanted:
        return normalize_article_number(number)
    return None


async def evaluate_retrieval(
    questions: Sequence[dict[str, Any]],
    retriever: RetrieverProtocol,
    embedder: QueryEmbedderProtocol | None = None,
    *,
    top_k: int = 5,
    verified_only: bool = False,
    chat_top_k: int | None = None,
    chat_min_score: float = 0.0,
    chat_max_distance: float | None = None,
    chat_source_chars: int | None = None,
) -> dict[str, Any]:
    """Evaluate retrieval metrics over questions with injectable retriever.

    With ``chat_top_k``, each question is also scored as the chat reads it:
    the first ``chat_top_k`` chunks of any law, refused when the best score
    (1 - cosine distance) is below ``chat_min_score``; chunks farther than
    ``chat_max_distance`` are dropped, as the chat drops them. For questions
    with ``answer_text``, the articles are shortened to ``chat_source_chars``.
    """
    total_in_set = len(questions)
    target_questions = [
        q for q in questions if not verified_only or q.get("lawyer_verified") is True
    ]

    evaluated_count = len(target_questions)
    if evaluated_count == 0:
        return {
            "total_in_dataset": total_in_set,
            "evaluated_count": 0,
            "verified_only": verified_only,
            "hit_at_1": 0.0,
            "hit_at_3": 0.0,
            "hit_at_5": 0.0,
            "mrr": 0.0,
            "per_question": [],
        }

    hits_1 = 0
    hits_3 = 0
    hits_5 = 0
    sum_rr = 0.0
    chat_hits = 0
    chat_refused = 0
    chat_other_law = 0
    chat_answers: list[bool] = []
    details = []

    for item in target_questions:
        q_id = item.get("id", "")
        q_text = item.get("question", "")
        expected = item.get("relevant_articles", [])

        fetch = top_k * FETCH_FACTOR
        if embedder is not None:
            query_vector = await embedder.embed_query(q_text)
            results = await retriever.retrieve(query_vector, limit=fetch)
        else:
            results = await retriever.retrieve(q_text, limit=fetch)

        law = item.get("law")
        own_law = law or DEFAULT_LAW
        chat = (
            chat_view(
                results,
                expected,
                own_law,
                chat_top_k,
                chat_min_score,
                chat_max_distance,
            )
            if chat_top_k is not None
            else None
        )
        if chat is not None and (answer := item.get("answer_text")):
            chat["answer_in_prompt"] = chat["hit"] and answer_in_prompt(
                results[:chat_top_k],
                expected,
                own_law,
                q_text,
                answer,
                chat_source_chars,
            )
            chat_answers.append(chat["answer_in_prompt"])
        results = [c for c in results if is_from_law(c, own_law)][:top_k]
        retrieved_articles = [
            extract_article_from_chunk(chunk, law) for chunk in results
        ]

        h1 = calculate_hit_at_k(retrieved_articles, expected, 1)
        h3 = calculate_hit_at_k(retrieved_articles, expected, 3)
        h5 = calculate_hit_at_k(retrieved_articles, expected, 5)
        rr = calculate_reciprocal_rank(retrieved_articles, expected, top_k)

        if h1:
            hits_1 += 1
        if h3:
            hits_3 += 1
        if h5:
            hits_5 += 1
        sum_rr += rr
        if chat is not None:
            chat_hits += chat["hit"]
            chat_refused += chat["refused"]
            chat_other_law += chat["other_law_sources"] > 0

        details.append(
            {
                "id": q_id,
                "question": q_text,
                "topic": item.get("topic", "unknown"),
                "lawyer_verified": item.get("lawyer_verified", False),
                "expected_articles": [normalize_article_number(a) for a in expected],
                "retrieved_articles": retrieved_articles[:top_k],
                "hit_at_1": h1,
                "hit_at_3": h3,
                "hit_at_5": h5,
                "reciprocal_rank": round(rr, 4),
                **({"chat": chat} if chat is not None else {}),
            }
        )

    report = {
        "timestamp": datetime.now(UTC).isoformat(),
        "total_in_dataset": total_in_set,
        "evaluated_count": evaluated_count,
        "verified_only": verified_only,
        "hit_at_1": round(hits_1 / evaluated_count, 4),
        "hit_at_3": round(hits_3 / evaluated_count, 4),
        "hit_at_5": round(hits_5 / evaluated_count, 4),
        "mrr": round(sum_rr / evaluated_count, 4),
        "per_question": details,
    }
    if chat_top_k is not None:
        report["chat"] = {
            "top_k": chat_top_k,
            "min_score": chat_min_score,
            "max_distance": chat_max_distance,
            "hit": round(chat_hits / evaluated_count, 4),
            "refused": chat_refused,
            "questions_with_other_law_sources": chat_other_law,
        }
        if chat_answers:
            report["chat"]["source_chars"] = chat_source_chars
            report["chat"]["answer_in_prompt"] = sum(chat_answers)
            report["chat"]["questions_with_answer_text"] = len(chat_answers)
    return report


def _distance(item: Any) -> float | None:
    """The item's cosine distance if it is a real, finite number, else None."""
    if not (isinstance(item, tuple) and len(item) > 1):
        return None
    d = item[1]
    if isinstance(d, bool) or not isinstance(d, (int, float)):
        return None
    return float(d) if math.isfinite(d) else None


def chat_view(
    results: Sequence[Any],
    expected: Sequence[Any],
    law: str,
    top_k: int,
    min_score: float,
    max_distance: float | None = None,
) -> dict[str, Any]:
    """The question as the chat reads it: its first ``top_k`` chunks, any law.

    As ``answer_from_sources`` does: refused (no hit) when there is no score,
    or when the best one (1 - the nearest cosine distance) is below
    ``min_score``; then chunks farther than ``max_distance`` are dropped
    (``_within_distance``), so the model never sees them.
    """
    top = list(results)[:top_k]
    # Like the chain: NaN, infinite or non-numeric distances are ignored.
    distances = [d for d in (_distance(item) for item in top) if d is not None]
    best = 1.0 - min(distances) if distances else None
    refused = best is None or best < min_score
    if max_distance is not None:
        top = [
            item
            for item in top
            if (d := _distance(item)) is not None and d <= max_distance
        ]
        refused = refused or not top
    articles = [extract_article_from_chunk(chunk, law) for chunk in top]
    other = sum(1 for chunk in top if not is_from_law(chunk, law))
    return {
        "sources": [
            f"{chunk_source(c) or ''}|{extract_article_from_chunk(c) or ''}"
            for c in top
        ],
        "best_score": None if best is None else round(best, 4),
        "refused": refused,
        "other_law_sources": other,
        "hit": not refused and calculate_hit_at_k(articles, expected, top_k),
    }


def answer_in_prompt(
    chunks: Sequence[Any],
    expected: Sequence[Any],
    law: str,
    question: str,
    answer: str,
    source_chars: int | None,
) -> bool:
    """Whether ``answer`` is still in a right article after the chat shortens it."""
    from services.rag.fast import focus_text

    for item in chunks:
        chunk = item[0] if isinstance(item, tuple) else item
        if not calculate_hit_at_k([extract_article_from_chunk(item, law)], expected, 1):
            continue
        text = chunk.text
        if source_chars is not None:
            text = focus_text(text, question, source_chars)
        if answer in text:
            return True
    return False


def format_console_report(report: dict[str, Any]) -> str:
    """Build clean ASCII summary of evaluation results."""
    lines = [
        "=" * 72,
        "         TAWKEEL RETRIEVAL EVALUATION REPORT (SCRUM-424)",
        "=" * 72,
        (
            f"Evaluated Questions: {report['evaluated_count']} / "
            f"{report['total_in_dataset']} "
            f"(verified_only={report['verified_only']})"
        ),
        "-" * 72,
        f"  Hit@1:  {report['hit_at_1'] * 100:6.2f}%",
        f"  Hit@3:  {report['hit_at_3'] * 100:6.2f}%",
        f"  Hit@5:  {report['hit_at_5'] * 100:6.2f}%",
        f"  MRR:    {report['mrr']:8.4f}",
        *(
            [
                (
                    f"  Chat (top {report['chat']['top_k']}, any law, min score "
                    f"{report['chat']['min_score']}): "
                    f"{report['chat']['hit'] * 100:6.2f}% found, "
                    f"{report['chat']['refused']} refused, "
                    f"{report['chat']['questions_with_other_law_sources']} with "
                    "another law's chunks"
                )
            ]
            if "chat" in report
            else []
        ),
        *(
            [
                (
                    "  Chat, answer still in the shortened article: "
                    f"{report['chat']['answer_in_prompt']} of "
                    f"{report['chat']['questions_with_answer_text']}"
                )
            ]
            if "answer_in_prompt" in report.get("chat", {})
            else []
        ),
        "=" * 72,
        (
            f"{'ID':<10} | {'Verified':<8} | {'Expected':<10} | "
            f"{'Retrieved':<18} | {'Hit@5':<5}"
        ),
        "-" * 72,
    ]
    for row in report.get("per_question", []):
        exp = ",".join(str(a) for a in row["expected_articles"])
        ret = ",".join(str(a) for a in row["retrieved_articles"] if a)
        ver = "Yes" if row["lawyer_verified"] else "No"
        hit = "YES" if row["hit_at_5"] else "NO"
        lines.append(f"{row['id']:<10} | {ver:<8} | {exp:<10} | {ret:<18} | {hit:<5}")
    lines.append("=" * 72)
    return "\n".join(lines)


def load_dataset(path: Path) -> list[dict[str, Any]]:
    """Load JSONL questions file."""
    if not path.is_file():
        raise FileNotFoundError(f"Evaluation dataset not found at: {path}")
    questions = []
    with open(path, "r", encoding="utf-8") as f:
        for idx, line in enumerate(f, 1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                questions.append(json.loads(stripped))
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Invalid JSON at line {idx} in {path}: {exc}"
                ) from exc
    return questions


def missing_laws(
    questions: Sequence[dict[str, Any]], source_counts: dict[str, int]
) -> list[str]:
    """Laws of the questions whose own articles have no embedded chunks.

    ``source_counts`` maps ``source_name`` to its number of embedded rows.
    Only a law's body articles count: its issuing articles alone (« (مواد
    الإصدار)») do not make it loaded. A question with no law is a
    ``DEFAULT_LAW`` question.
    """
    loaded: dict[str, int] = {}
    for source, count in source_counts.items():
        name = normalize_law_name(source)
        loaded[name] = loaded.get(name, 0) + count
    laws = {q.get("law") or DEFAULT_LAW for q in questions}
    return sorted(law for law in laws if not loaded.get(normalize_law_name(law)))


async def run_live_evaluation(
    eval_set_path: Path,
    output_path: Path | None,
    verified_only: bool,
    *,
    embedder: QueryEmbedderProtocol | None = None,
    retriever: RetrieverProtocol | None = None,
) -> dict[str, Any]:
    """Run the questions against the app's real embedder and ``legal_chunks``.

    Builds the embedder exactly as the chat does (``get_chat_embedder``: model,
    server and timeout from the settings, which also read ``.env``) and
    searches with ``PgVectorRetriever`` (SCRUM-583). Refuses to run when a law
    the questions name has no embedded chunks, so a 0% is never reported for
    a law that isn't loaded.

    Tests pass both ``embedder`` and ``retriever``; then no database is used.
    """
    if (embedder is None) != (retriever is None):
        raise ValueError("pass both embedder and retriever, or neither")
    questions = load_dataset(eval_set_path)
    if embedder is not None and retriever is not None:
        return _finish(
            await evaluate_retrieval(
                questions, retriever, embedder, verified_only=verified_only
            ),
            output_path,
        )

    engine = None
    try:
        from services.rag.embedder import DEFAULT_API_BASE, OllamaEmbedder
        from services.rag.retrieval import PgVectorRetriever
        from sqlalchemy import create_engine, func, select
        from sqlalchemy.orm import Session

        from app.core.config import get_settings
        from app.db.models import LegalChunk

        settings = get_settings()
        live_embedder = OllamaEmbedder(
            model=settings.embedding_model,
            api_base=settings.embedding_api_base
            or settings.llm_api_base
            or DEFAULT_API_BASE,
            timeout=settings.llm_timeout_seconds,
        )
        engine = create_engine(
            settings.sqlalchemy_database_url, connect_args={"connect_timeout": 3}
        )
        with Session(engine) as session:
            rows = session.execute(
                select(LegalChunk.source_name, func.count(LegalChunk.id))
                .where(LegalChunk.embedding.is_not(None))
                .group_by(LegalChunk.source_name)
            )
            missing = missing_laws(questions, {name: n for name, n in rows})
            if missing:
                raise RuntimeError(
                    "No embedded chunks for: "
                    + ", ".join(missing)
                    + ". Load that law first (scripts/load_corpus.py)."
                )
            report = await evaluate_retrieval(
                questions,
                PgVectorRetriever(session),
                live_embedder,
                verified_only=verified_only,
                chat_top_k=settings.rag_chat_top_k,
                chat_min_score=settings.retrieval_min_score,
                chat_max_distance=settings.rag_max_distance,
                chat_source_chars=settings.rag_chat_source_chars,
            )
    except RuntimeError:
        raise
    except Exception as exc:
        first_line = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
        raise RuntimeError(
            f"Live retrieval evaluation failed ({type(exc).__name__}): {first_line}. "
            "Check DATABASE_URL and the .env settings, and that Ollama is running."
        ) from exc
    finally:
        if engine is not None:
            engine.dispose()
    return _finish(report, output_path)


def default_output_for(dataset: Path, verified_only: bool = False) -> Path:
    """The baseline file for the default set; one file per other set.

    ``--verified-only`` runs get a ``_verified`` suffix, so they never
    overwrite the full baseline.
    """
    if dataset.resolve() == DEFAULT_EVAL_SET.resolve():
        path = DEFAULT_OUTPUT
    else:
        stem = dataset.stem.removeprefix("retrieval_eval_set_") or dataset.stem
        path = DEFAULT_OUTPUT.parent / f"retrieval_{stem}.json"
    if verified_only:
        path = path.with_name(f"{path.stem}_verified{path.suffix}")
    return path


def _finish(report: dict[str, Any], output_path: Path | None) -> dict[str, Any]:
    print(format_console_report(report))
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print(f"Report written to {output_path}")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Evaluate RAG legal retrieval Hit@5 on labor law questions."
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_EVAL_SET,
        help="Path to evaluation questions JSONL file.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help=(
            "Path to write output metrics JSON file. Default: "
            "retrieval_baseline.json for the default set, otherwise "
            "retrieval_<set name>.json, with _verified added for "
            "--verified-only, so runs don't overwrite each other."
        ),
    )
    parser.add_argument(
        "--verified-only",
        action="store_true",
        help="Evaluate only questions marked lawyer_verified=true.",
    )
    args = parser.parse_args()

    try:
        output = args.output or default_output_for(args.dataset, args.verified_only)
        asyncio.run(run_live_evaluation(args.dataset, output, args.verified_only))
    except RuntimeError as err:
        sys.stderr.write(f"\n[ERROR] {err}\n\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
