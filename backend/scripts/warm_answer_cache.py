"""Prepare saved answers for the fixed suggested questions (SCRUM-462, SCRUM-691).

Asks each fixed starter question once with the chat's own settings and saves
every fully supported answer in the answer cache file (RAG_ANSWER_CACHE_PATH),
so these questions are answered at once afterwards. Questions already saved are
skipped. Only questions in ``SUGGESTED_QUESTIONS`` are allowed so arbitrary
user-typed questions never enter the cache.

Run from backend/ with Ollama and the database up, before starting the backend
(a running backend reads the file only when it starts):

    uv run python -m scripts.warm_answer_cache
"""

from __future__ import annotations

import asyncio
import sys
import time

from services.llm.factory import get_llm_provider
from services.llm.fallback import primary_of
from services.llm.outbound import register_outbound_filter
from services.llm.redaction.outbound_filter import build_default_outbound_filter
from services.llm.redaction.store import InMemoryPlaceholderStore
from services.llm.usage import configure_meter
from services.rag.answer_cache import (
    SUGGESTED_QUESTIONS,
    AnswerCache,
    question_key_hash,
)
from services.rag.chain import answer_question
from services.rag.chat import RagSettings
from services.rag.embedder import build_embedder
from services.rag.retrieval import PgVectorRetriever
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.llm.metering import build_meter

# Re-exported from services.rag.answer_cache (kept in sync with frontend).
__all__ = ["SUGGESTED_QUESTIONS", "warm", "main"]


async def warm(questions: list[str]) -> None:
    settings = get_settings()
    if not settings.rag_answer_cache_path:
        sys.exit("RAG_ANSWER_CACHE_PATH is empty: nothing would be saved.")
    allowed_hashes = {question_key_hash(q) for q in SUGGESTED_QUESTIONS}
    if any(question_key_hash(q) not in allowed_hashes for q in questions):
        sys.exit(
            "Only fixed SUGGESTED_QUESTIONS may be warmed (SCRUM-691). "
            "Add new starter questions to "
            "services.rag.answer_cache.SUGGESTED_QUESTIONS first."
        )
    cache = AnswerCache(
        settings.rag_answer_cache_path,
        similarity=settings.rag_answer_cache_similarity,
    )
    rag = RagSettings.for_chat(settings)
    # Needed by openai (chat or embeddings): the app's redaction, with the
    # placeholders kept in memory only, and the spending guard.
    register_outbound_filter(
        build_default_outbound_filter(store=InMemoryPlaceholderStore())
    )
    configure_meter(build_meter(settings))
    provider = primary_of(get_llm_provider(settings))  # never the fallback (SCRUM-487)
    embedder = build_embedder(settings)
    engine = create_engine(settings.sqlalchemy_database_url)
    try:
        with Session(engine) as db:
            for question in questions:
                before = len(cache)
                started = time.perf_counter()
                outcome = await answer_question(
                    question,
                    embedder=embedder,
                    retriever=PgVectorRetriever(db),
                    provider=provider,
                    top_k=rag.top_k,
                    max_distance=rag.max_distance,
                    min_score=rag.min_score,
                    max_claims=rag.max_claims,
                    source_chars=rag.source_chars,
                    cache=cache,
                )
                seconds = time.perf_counter() - started
                if outcome.ok and outcome.attempts == 0 and outcome.source_count:
                    result = "already saved"
                elif len(cache) > before:
                    result = "saved"
                elif outcome.ok and outcome.answer.has_unsupported_claims:
                    result = "not saved (unsupported parts)"
                else:
                    status = outcome.answer.status.value if outcome.answer else None
                    result = f"not saved ({status or outcome.failure.value})"
                print(f"{seconds:6.1f}s  {result:<28} {question}")
    finally:
        engine.dispose()
    print(f"Answer cache: {len(cache)} answers in {cache.path}")


def main() -> None:
    asyncio.run(warm(sys.argv[1:] or list(SUGGESTED_QUESTIONS)))


if __name__ == "__main__":
    main()
