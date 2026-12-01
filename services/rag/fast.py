"""Faster legal answers for the chat on a CPU (SCRUM-462).

On a CPU almost all the waiting is the model reading the prompt and writing
the answer, so the chat path makes both smaller and shows the answer as it
is written:

- ``focus_text``: each article is cut to the sentences that share the most
  words with the question (its first sentence is always kept), so the model
  reads less;
- ``MAX_CLAIMS_RULE``: the model is asked for a few short claims;
- ``ClaimStreamParser``: the model's JSON is read while it is being written,
  and every finished claim is checked against the sources and handed to
  ``on_claim`` right away. Once ``max_claims`` claims are done the model is
  stopped, so a long answer can never make the client wait longer.

The evaluated chain (``answer_from_sources``, SCRUM-325) is unchanged; this
path is used only when the chat asks for it.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Iterable
from typing import Any

from pydantic import ValidationError

from services.llm.exceptions import OutputValidationError
from services.llm.models import LLMMessage, LLMParameters, MessageRole
from services.llm.provider import BaseLLMProvider
from services.llm.structured import (
    _classify_provider_error,
    _structured_parameters,
    _with_schema_instructions,
    validate_output,
)
from services.rag.citations import _ground_claim, ground_answer, language_problem
from services.rag.embedder import normalize_for_embedding
from services.rag.prompts import build_messages
from services.rag.schemas import (
    AnswerStatus,
    Claim,
    GroundedAnswer,
    GroundedClaim,
    LegalAnswer,
)
from services.rag.sources import LabeledSource, SourceContext

logger = logging.getLogger(__name__)

ELLIPSIS = " … "
MAX_CLAIMS_RULE = (
    "11. اكتب {n} ادعاءات على الأكثر، وكل ادعاء جملة واحدة قصيرة وبسيطة "
    "يفهمها أي شخص. ابدأ بأهم معلومة تجيب عن السؤال."
)

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!؟?؛:])\s+|\n+")
_WORD_RE = re.compile(r"[\w؀-ۿ]+")


def _words(text: str) -> set[str]:
    """Content words (3+ letters), normalized like the embedder's input."""
    return {w for w in _WORD_RE.findall(normalize_for_embedding(text)) if len(w) > 2}


def _overlap(sentence_words: set[str], question_words: set[str]) -> int:
    """Shared words, counting a match when one word contains the other.

    Arabic adds prefixes (ال، و، ب، ل) and suffixes, so "الإجازة" and "إجازة"
    should match without a stemmer.
    """
    hits = 0
    for q in question_words:
        if any(q in w or w in q for w in sentence_words if len(w) > 2):
            hits += 1
    return hits


def focus_text(text: str, question: str, max_chars: int) -> str:
    """The parts of an article most related to the question, in article order.

    Text within ``max_chars`` is returned unchanged. Otherwise the first
    sentence (it names the subject) is kept, then the sentences sharing the most
    words with the question, until ``max_chars``. Skipped parts become " … ".
    """
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1")
    if len(text) <= max_chars:
        return text
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(text) if s and s.strip()]
    if not sentences:
        return text[:max_chars]
    question_words = _words(question)
    ranked = sorted(
        range(1, len(sentences)),
        key=lambda i: (-_overlap(_words(sentences[i]), question_words), i),
    )
    chosen = {0}
    used = len(sentences[0])
    for i in ranked:
        cost = len(sentences[i]) + len(ELLIPSIS)
        if used + cost > max_chars:
            continue
        chosen.add(i)
        used += cost
    if used > max_chars:  # the first sentence alone is too long
        return sentences[0][:max_chars].rstrip() + "…"
    parts: list[str] = []
    previous = -1
    for i in sorted(chosen):
        if parts and i != previous + 1:
            parts.append(ELLIPSIS.strip())
        parts.append(sentences[i])
        previous = i
    if previous != len(sentences) - 1:
        parts.append(ELLIPSIS.strip())
    return " ".join(parts)


def focused_context(
    context: SourceContext, question: str, max_chars: int | None
) -> SourceContext:
    """The same labels with shorter texts, for the prompt only.

    Grounding and citations keep using the full ``context``.
    """
    if max_chars is None:
        return context
    return SourceContext(
        sources=tuple(
            LabeledSource(
                label=s.label,
                chunk=s.chunk.model_copy(
                    update={"text": focus_text(s.chunk.text, question, max_chars)}
                ),
            )
            for s in context.sources
        )
    )


def with_max_claims(
    messages: list[LLMMessage], max_claims: int | None
) -> list[LLMMessage]:
    """Add the short-answer rule to the system message.

    The rule is constant for a given ``max_claims``, so the start of the prompt
    stays identical between questions and the model server can reuse it.
    """
    if max_claims is None:
        return messages
    rule = MAX_CLAIMS_RULE.format(n=max_claims)
    if messages and messages[0].role == MessageRole.SYSTEM:
        return [LLMMessage.system(f"{messages[0].content}\n{rule}"), *messages[1:]]
    return [LLMMessage.system(rule), *messages]


class ClaimStreamParser:
    """Finds each finished object of the top-level ``claims`` array in a JSON stream.

    Feed it the model output piece by piece; ``feed`` returns the claims
    (as dicts) completed by that piece. Anything it cannot parse is skipped;
    the full output is validated again at the end anyway.
    """

    def __init__(self) -> None:
        self._depth = 0
        self._in_string = False
        self._escape = False
        self._string: list[str] = []
        self._last_string: str | None = None
        self._key: str | None = None
        self._claims_depth: int | None = None  # depth inside the claims array
        self._capture: list[str] | None = None

    def feed(self, piece: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for char in piece:
            if self._capture is not None:
                self._capture.append(char)
            if self._in_string:
                if self._escape:
                    self._escape = False
                elif char == "\\":
                    self._escape = True
                elif char == '"':
                    self._in_string = False
                    self._last_string = "".join(self._string)
                    self._string = []
                    continue
                if self._depth == 1:
                    self._string.append(char)
                continue
            if char == '"':
                self._in_string = True
                self._string = []
            elif char == ":" and self._depth == 1:
                self._key = self._last_string
            elif char in "{[":
                if (
                    char == "["
                    and self._depth == 1
                    and self._key == "claims"
                    and self._claims_depth is None
                ):
                    self._claims_depth = 2
                elif (
                    char == "{"
                    and self._claims_depth is not None
                    and self._depth == self._claims_depth
                ):
                    self._capture = ["{"]
                self._depth += 1
            elif char in "}]":
                self._depth -= 1
                if (
                    char == "}"
                    and self._capture is not None
                    and self._depth == self._claims_depth
                ):
                    text = "".join(self._capture)
                    self._capture = None
                    try:
                        value = json.loads(text)
                    except ValueError:
                        continue
                    if isinstance(value, dict):
                        found.append(value)
                elif (
                    char == "]"
                    and self._claims_depth is not None
                    and self._depth == self._claims_depth - 1
                ):
                    self._claims_depth = -1  # the claims array is closed
        return found


def _arabic_claim(value: dict[str, Any]) -> Claim | None:
    try:
        claim = Claim.model_validate(value)
    except ValidationError:
        return None
    return None if language_problem(claim.text) else claim


def _ms(start: float) -> int:
    return round((time.perf_counter() - start) * 1000)


async def stream_answer(
    question: str,
    sources: Iterable[Any],
    *,
    provider: BaseLLMProvider,
    max_claims: int | None = None,
    source_chars: int | None = None,
    on_claim: Callable[[GroundedClaim], None] | None = None,
    params: LLMParameters | None = None,
):
    """Answer from sources in one streamed model call (see the module docstring).

    Returns an ``AnswerOutcome`` like ``answer_from_sources(repair=False)``:
    one attempt; non-Arabic claims are dropped; unknown labels make a claim
    unsupported. If the model stops or fails after some claims, those claims
    are the answer.
    """
    from services.rag.chain import AnswerFailure, AnswerOutcome, normalize_question

    if max_claims is not None and max_claims < 1:
        raise ValueError("max_claims must be at least 1")
    text = normalize_question(question)
    if text is None:
        return AnswerOutcome.failed(AnswerFailure.INVALID_QUESTION)
    context = SourceContext.from_chunks(sources)
    if not context.sources:
        logger.info("RAG answer: no sources, LLM not called")
        return AnswerOutcome.success(
            GroundedAnswer(status=AnswerStatus.NO_SOURCE), 0, 0
        )

    messages = with_max_claims(
        build_messages(text, focused_context(context, text, source_chars)), max_claims
    )
    conversation = _with_schema_instructions(messages, LegalAnswer)
    parameters = _structured_parameters(params, LegalAnswer)

    parser = ClaimStreamParser()
    raw: list[str] = []
    claims: list[Claim] = []
    stopped = False
    failure: AnswerFailure | None = None
    started = time.perf_counter()
    first_claim_ms = -1
    stream = provider.astream(conversation, parameters)
    try:
        async for chunk in stream:
            raw.append(chunk.delta)
            for value in parser.feed(chunk.delta):
                claim = _arabic_claim(value)
                if claim is None:
                    continue
                claims.append(claim)
                if first_claim_ms < 0:
                    first_claim_ms = _ms(started)
                if on_claim is not None:
                    try:
                        on_claim(_ground_claim(claim.text, claim.source_ids, context))
                    except Exception:  # a display hook must never break answering
                        logger.warning("RAG on_claim callback failed", exc_info=True)
                if max_claims is not None and len(claims) >= max_claims:
                    stopped = True
                    break
            if stopped:
                break
    except Exception as exc:  # never raise to the caller
        kind, _transient = _classify_provider_error(exc)
        logger.warning("RAG stream failed: %s (%s)", kind.value, type(exc).__name__)
        failure = AnswerFailure(kind.value)
    finally:
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            try:
                await aclose()  # stops the model when we stopped reading early
            except Exception:
                logger.debug("Closing the model stream failed", exc_info=True)
    llm_ms = _ms(started)

    answer: LegalAnswer | None = None
    if not stopped and failure is None:
        try:
            answer = validate_output("".join(raw), LegalAnswer)
        except OutputValidationError as exc:
            failure = AnswerFailure(exc.kind)
    if answer is None and claims:
        answer = LegalAnswer(status=AnswerStatus.ANSWERED, claims=claims)
    if answer is None:
        logger.warning(
            "RAG answer failed: %s (attempts=1 sources=%d llm_ms=%d)",
            failure.value if failure else "unknown",
            len(context),
            llm_ms,
        )
        return AnswerOutcome.failed(
            failure or AnswerFailure.INVALID_JSON, 1, len(context)
        )

    answer = answer.model_copy(
        update={"claims": [c for c in answer.claims if not language_problem(c.text)]}
    )
    if answer.status == AnswerStatus.ANSWERED and not answer.claims:
        return AnswerOutcome.success(
            GroundedAnswer(status=AnswerStatus.NO_SOURCE), 1, len(context)
        )
    grounded = ground_answer(answer, context)
    logger.info(
        "RAG answer: status=%s claims=%d unsupported=%d citations=%d attempts=1 "
        "sources=%d first_claim_ms=%d llm_ms=%d stopped_early=%s",
        grounded.status.value,
        len(grounded.claims),
        sum(not c.supported for c in grounded.claims),
        len(grounded.citations),
        len(context),
        first_claim_ms,
        llm_ms,
        stopped,
    )
    return AnswerOutcome.success(grounded, 1, len(context))
