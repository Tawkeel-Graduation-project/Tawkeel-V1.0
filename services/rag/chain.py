"""Answer a legal question from retrieved sources, with citations (SCRUM-323).

``answer_question`` runs: validate question -> embed -> retrieve -> optional
distance filter -> label sources -> structured LLM call with the source-label
validator -> ground the answer. ``answer_from_sources`` is the second half, for
callers that already hold the sources (and for the live smoke test).

Nothing here raises for runtime failures: every outcome is an ``AnswerOutcome``
with a typed ``AnswerFailure`` that SCRUM-309 maps to user-facing messages.
Exception text, question text, and answer text are never put in the outcome or
logged at INFO or above.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from app.db.vector_store import MAX_SEARCH_LIMIT, validate_embedding
from services.llm.fallback import track_degraded
from services.llm.models import LLMParameters
from services.llm.provider import BaseLLMProvider
from services.llm.structured import FailureKind, generate_structured
from services.rag.answer_cache import AnswerCache
from services.rag.citations import (
    ground_answer,
    language_problem,
    make_source_validator,
)
from services.rag.fast import prompt_version, stream_answer
from services.rag.prompts import build_messages
from services.rag.retrieval import QueryEmbedder, Retriever
from services.rag.schemas import (
    AnswerStatus,
    GroundedAnswer,
    GroundedClaim,
    LegalAnswer,
)
from services.rag.sources import MAX_SOURCES, LegalChunkLike, SourceChunk, SourceContext

logger = logging.getLogger(__name__)

# Long enough for a detailed scenario question, short enough to keep the prompt
# small for local models and to bound embedding cost.
MAX_QUESTION_CHARS = 2000
DEFAULT_TOP_K = MAX_SOURCES


class AnswerFailure(StrEnum):
    """Why no answer was produced. Includes every ``FailureKind`` value."""

    INVALID_QUESTION = "invalid_question"
    EMBEDDING_UNAVAILABLE = "embedding_unavailable"
    RETRIEVAL_UNAVAILABLE = "retrieval_unavailable"
    INVALID_JSON = FailureKind.INVALID_JSON.value
    SCHEMA_MISMATCH = FailureKind.SCHEMA_MISMATCH.value
    SEMANTIC_INVALID = FailureKind.SEMANTIC_INVALID.value
    PROVIDER_UNAVAILABLE = FailureKind.PROVIDER_UNAVAILABLE.value
    PROVIDER_REFUSAL = FailureKind.PROVIDER_REFUSAL.value
    TIMEOUT = FailureKind.TIMEOUT.value
    CONFIGURATION_ERROR = FailureKind.CONFIGURATION_ERROR.value


@dataclass(frozen=True)
class AnswerOutcome:
    """Result of the chain.

    ``ok`` means ``answer`` holds a grounded answer (which may be ``no_source`` or
    ``needs_clarification``). ``attempts`` counts LLM calls (0 if none were made);
    ``source_count`` is the number of labelled sources shown to the model.
    """

    ok: bool
    answer: GroundedAnswer | None
    failure: AnswerFailure | None
    attempts: int = 0
    source_count: int = 0

    def __post_init__(self) -> None:
        if self.ok != (self.answer is not None) or self.ok == (
            self.failure is not None
        ):
            raise ValueError("ok must have an answer and no failure, or vice versa")

    @classmethod
    def success(
        cls, answer: GroundedAnswer, attempts: int, source_count: int
    ) -> AnswerOutcome:
        return cls(True, answer, None, attempts, source_count)

    @classmethod
    def failed(
        cls, failure: AnswerFailure, attempts: int = 0, source_count: int = 0
    ) -> AnswerOutcome:
        return cls(False, None, failure, attempts, source_count)


def normalize_question(question: object) -> str | None:
    """The stripped question, or None if it is empty, too long, or not text."""
    if not isinstance(question, str):
        return None
    text = question.strip()
    if not text or len(text) > MAX_QUESTION_CHARS or "\x00" in text:
        return None
    return text


def _ms(start: float) -> int:
    return round((time.perf_counter() - start) * 1000)


def _within_distance(
    results: Iterable[tuple[LegalChunkLike, float]], max_distance: float | None
) -> list[tuple[LegalChunkLike, float]]:
    kept = []
    for chunk, distance in results:
        if max_distance is not None and not (
            math.isfinite(distance) and distance <= max_distance
        ):
            continue
        kept.append((chunk, distance))
    return kept


async def answer_from_sources(
    question: str,
    sources: Iterable[SourceChunk | LegalChunkLike | tuple[LegalChunkLike, float]],
    *,
    provider: BaseLLMProvider,
    params: LLMParameters | None = None,
    repair: bool = True,
) -> AnswerOutcome:
    """Answer ``question`` from already-retrieved sources (rank order).

    Returns ``no_source`` without calling the LLM when no valid source remains.

    ``repair`` (default, as evaluated in SCRUM-325): an answer citing unknown
    labels or written in another language is sent back to the model once to
    be fixed. ``repair=False`` makes one attempt only and grounds whatever
    comes back: unknown labels make a claim "unsupported" and non-Arabic
    claims are dropped. On a CPU this saves a whole second generation.
    """
    text = normalize_question(question)
    if text is None:
        return AnswerOutcome.failed(AnswerFailure.INVALID_QUESTION)

    context = SourceContext.from_chunks(sources)
    if not context.sources:
        logger.info("RAG answer: no sources, LLM not called")
        return AnswerOutcome.success(
            GroundedAnswer(status=AnswerStatus.NO_SOURCE), 0, 0
        )

    started = time.perf_counter()
    result = await generate_structured(
        provider,
        build_messages(text, context),
        LegalAnswer,
        params=params,
        max_attempts=2 if repair else 1,
        semantic_validator=make_source_validator(context) if repair else None,
    )
    llm_ms = _ms(started)
    if not result.ok:
        logger.warning(
            "RAG answer failed: %s (attempts=%d sources=%d llm_ms=%d)",
            result.failure.value,
            result.attempts,
            len(context),
            llm_ms,
        )
        return AnswerOutcome.failed(
            AnswerFailure(result.failure.value), result.attempts, len(context)
        )

    answer = result.value
    if not repair:
        # Without the repair round, keep only Arabic claims (validator rule).
        answer = answer.model_copy(
            update={
                "claims": [c for c in answer.claims if not language_problem(c.text)]
            }
        )
    try:
        grounded = ground_answer(answer, context)
    except Exception as exc:  # never raise to the caller
        logger.warning("RAG grounding crashed: %s", type(exc).__name__)
        logger.debug("Grounding crash details", exc_info=True)
        return AnswerOutcome.failed(
            AnswerFailure.SEMANTIC_INVALID, result.attempts, len(context)
        )

    logger.info(
        "RAG answer: status=%s claims=%d unsupported=%d citations=%d "
        "attempts=%d sources=%d llm_ms=%d",
        grounded.status.value,
        len(grounded.claims),
        sum(not claim.supported for claim in grounded.claims),
        len(grounded.citations),
        result.attempts,
        len(context),
        llm_ms,
    )
    return AnswerOutcome.success(grounded, result.attempts, len(context))


async def answer_question(
    question: str,
    *,
    embedder: QueryEmbedder,
    retriever: Retriever,
    provider: BaseLLMProvider,
    top_k: int = DEFAULT_TOP_K,
    max_distance: float | None = None,
    min_score: float | None = None,
    params: LLMParameters | None = None,
    repair: bool = True,
    on_sources: Callable[[Sequence[tuple[LegalChunkLike, float]]], None] | None = None,
    max_claims: int | None = None,
    source_chars: int | None = None,
    on_claim: Callable[[GroundedClaim], None] | None = None,
    cache: AnswerCache | None = None,
    allow_clarification: bool | None = None,
) -> AnswerOutcome:
    """Answer a legal question from the corpus, with citations.

    ``on_sources`` is called with the sources that will be sent to the model,
    right before the (slow) model call, so a caller can show them early
    (SCRUM-462). It is not called when the chain refuses before the model.
    ``repair``: see ``answer_from_sources``.

    Chat speed-ups (SCRUM-462, all off by default so the evaluated chain is
    unchanged): ``max_claims`` and ``source_chars`` make the answer shorter and
    the prompt smaller, and ``on_claim`` receives each checked claim while the
    model is still writing; any of them switches to the single streamed call in
    ``services.rag.fast.stream_answer`` (``repair`` is then ignored).
    ``cache`` reuses a saved answer for the same question and the same
    sources, and saves new fully supported answers. ``allow_clarification``
    (True: only when really needed, False: never) also uses the streamed call.

    ``top_k`` chunks are retrieved; at most ``MAX_SOURCES`` reach the model.
    Results with a cosine distance above ``max_distance`` are dropped when it is
    set. The confidence of a result is its cosine similarity, 1 - its distance.
    If there are no results or the best confidence is below
    ``min_score`` (defaults to ``Settings.retrieval_min_score``), the chain
    returns a ``no_source`` refusal immediately without calling the LLM.
    A score equal to ``min_score`` is accepted.
    ``top_k`` outside 1..``MAX_SEARCH_LIMIT`` is a programming error and
    raises ``ValueError``.
    """
    if isinstance(top_k, bool) or not isinstance(top_k, int):
        raise ValueError("top_k must be an integer")
    if not 1 <= top_k <= MAX_SEARCH_LIMIT:
        raise ValueError(f"top_k must be from 1 to {MAX_SEARCH_LIMIT}")

    if min_score is None:
        from app.core.config import get_settings

        min_score = get_settings().retrieval_min_score

    if isinstance(min_score, bool) or not isinstance(min_score, (int, float)):
        raise ValueError("min_score must be a numeric value")

    text = normalize_question(question)
    if text is None:
        logger.info("RAG answer: invalid question rejected")
        return AnswerOutcome.failed(AnswerFailure.INVALID_QUESTION)

    started = time.perf_counter()
    try:
        embedding = validate_embedding(await embedder.embed_query(text))
    except Exception as exc:  # never raise to the caller
        logger.warning(
            "RAG embedding failed: %s (embed_ms=%d)", type(exc).__name__, _ms(started)
        )
        return AnswerOutcome.failed(AnswerFailure.EMBEDDING_UNAVAILABLE)
    embed_ms = _ms(started)

    started = time.perf_counter()
    try:
        results = list(await retriever.retrieve(embedding, limit=top_k))
    except Exception as exc:  # never raise to the caller
        logger.warning(
            "RAG retrieval failed: %s (retrieve_ms=%d)",
            type(exc).__name__,
            _ms(started),
        )
        return AnswerOutcome.failed(AnswerFailure.RETRIEVAL_UNAVAILABLE)
    retrieve_ms = _ms(started)

    # Low retrieval confidence triggers refusal before model call (SCRUM-326).
    if not results:
        logger.info("RAG retrieval: no results, LLM not called")
        return AnswerOutcome.success(
            GroundedAnswer(status=AnswerStatus.NO_SOURCE), 0, 0
        )

    # The retriever returns cosine DISTANCE (lower = closer, 0..2); the
    # threshold is a cosine SIMILARITY (higher = closer, SCRUM-326), so the
    # confidence is 1 - the nearest distance. Comparing the distances directly
    # inverted the gate: unrelated articles passed and close ones could be
    # refused (found 1 Dec in manual testing).
    valid_distances: list[float] = [
        float(item[1])
        for item in results
        if isinstance(item, tuple)
        and len(item) > 1
        and item[1] is not None
        and not isinstance(item[1], bool)
        and isinstance(item[1], (int, float))
        and math.isfinite(item[1])
    ]

    if not valid_distances:
        logger.info("RAG retrieval: no valid numeric scores, LLM not called")
        return AnswerOutcome.success(
            GroundedAnswer(status=AnswerStatus.NO_SOURCE), 0, 0
        )

    best_score = 1.0 - min(valid_distances)
    # Equal is accepted; strictly below triggers refusal
    if best_score < min_score:
        logger.info(
            "RAG retrieval: confidence below threshold (best=%.4f, min=%.4f), "
            "LLM not called",
            best_score,
            min_score,
        )
        return AnswerOutcome.success(
            GroundedAnswer(status=AnswerStatus.NO_SOURCE), 0, 0
        )

    kept = _within_distance(results, max_distance)
    logger.info(
        "RAG retrieval: retrieved=%d kept=%d best=%.4f scores=%s articles=%s "
        "embed_ms=%d retrieve_ms=%d",
        len(results),
        len(kept),
        best_score,
        ",".join(f"{1.0 - d:.3f}" for d in valid_distances),
        ",".join(str(getattr(c, "article_number", None) or "-") for c, _d in kept),
        embed_ms,
        retrieve_ms,
    )
    if on_sources is not None and kept:
        try:
            on_sources(kept[:MAX_SOURCES])
        except Exception:  # a display hook must never break answering
            logger.warning("RAG on_sources callback failed", exc_info=True)
    # Only built for the cache, so a bad row is not reported twice.
    source_ids = (
        [str(s.chunk.chunk_id) for s in SourceContext.from_chunks(kept).sources]
        if cache is not None
        else []
    )
    # Saved answers belong to one model and one version of the rules: a rule
    # change must not serve answers written under the old rules (1 Dec: the
    # cache replayed answers from before the confidence and sentence fixes).
    model = f"{getattr(provider, 'model_name', '')}|" + (
        prompt_version(max_claims, source_chars) if cache is not None else ""
    )
    if cache is not None and source_ids:
        try:
            cached = cache.lookup(text, embedding, source_ids, model)
        except Exception as exc:  # the cache must never break answering
            logger.warning("RAG answer cache lookup failed: %s", type(exc).__name__)
            cached = None
        if cached is not None:
            logger.info("RAG answer: cache hit (sources=%d)", len(source_ids))
            if on_claim is not None:
                for claim in cached.claims:
                    try:
                        on_claim(claim)
                    except Exception:
                        logger.warning("RAG on_claim callback failed", exc_info=True)
            return AnswerOutcome.success(cached, 0, len(source_ids))

    # SCRUM-487: an answer from the local fallback isn't saved, or it would be
    # served under the primary model's key once OpenAI is back.
    with track_degraded() as degraded:
        outcome = await _answer(
            text,
            kept,
            provider=provider,
            params=params,
            repair=repair,
            max_claims=max_claims,
            source_chars=source_chars,
            on_claim=on_claim,
            allow_clarification=allow_clarification,
        )
    if (
        cache is not None
        and not degraded.used
        and outcome.ok
        and outcome.answer is not None
        and source_ids
    ):
        try:
            cache.store(text, embedding, source_ids, model, outcome.answer)
        except Exception as exc:
            logger.warning("RAG answer cache store failed: %s", type(exc).__name__)
    return outcome


async def _answer(
    text,
    kept,
    *,
    provider,
    params,
    repair,
    max_claims,
    source_chars,
    on_claim,
    allow_clarification,
):
    """The model's answer: the streaming chain with any speed option, else the
    evaluated one."""
    if (
        on_claim is not None
        or max_claims is not None
        or source_chars is not None
        or allow_clarification is not None
    ):
        return await stream_answer(
            text,
            kept,
            provider=provider,
            max_claims=max_claims,
            source_chars=source_chars,
            on_claim=on_claim,
            params=params,
            allow_clarification=allow_clarification,
        )
    return await answer_from_sources(
        text, kept, provider=provider, params=params, repair=repair
    )
