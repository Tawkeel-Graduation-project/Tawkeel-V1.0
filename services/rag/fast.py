"""Faster legal answers for the chat on a CPU (SCRUM-462).

On a CPU almost all the waiting is the model reading the prompt and writing
the answer, so the chat path makes both smaller and shows the answer as it
is written:

- ``focus_text``: each article is cut to the sentences that share the most
  words with the question (its first sentence and its notes are always kept),
  so the model reads less;
- ``MAX_CLAIMS_RULE``: the model is asked for a few short claims;
- ``ClaimStreamParser``: the model's JSON is read while it is being written,
  and every finished claim is checked against the sources and handed to
  ``on_claim`` right away. Once ``max_claims`` claims are done the model is
  stopped, so a long answer can never make the client wait longer.

The evaluated chain (``answer_from_sources``, SCRUM-325) is unchanged; this
path is used only when the chat asks for it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Callable, Iterable
from typing import Any

from pydantic import ValidationError

from services.llm.exceptions import BudgetExceededError, OutputValidationError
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
from services.rag.notes import split_notes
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
# Raise it when ``focus_text`` changes: answers saved from the old shorter text
# are then not reused (see ``prompt_version``).
FOCUS_VERSION = 2
MAX_CLAIMS_RULE = (
    "11. اكتب {n} ادعاءات على الأكثر. كل ادعاء جملة كاملة بلغة بسيطة يفهمها أي "
    "شخص. لا تقطع جملة المادة ولا تحذف شروطها (إذا، إلا إذا، بشرط، في حالة): "
    "الحكم من غير شرطه خطأ. ابدأ بأهم معلومة تجيب عن السؤال نفسه. إذا كانت "
    "المصادر عن موضوع قريب لكنها لا تجيب عن السؤال نفسه، فاجعل status بقيمة "
    '"no_source".'
)
# The chat allows one clarification at most (SCRUM-462): ask only when the
# question can't be understood, and never again once the client has clarified.
CLARIFY_RARELY_RULE = (
    "12. لا تطلب توضيحاً إلا إذا كان السؤال غير مفهوم إطلاقاً. إذا كان السؤال "
    "عن حق أو قاعدة عامة فأجب بالقاعدة العامة من المصادر."
)
NO_CLARIFICATION_RULE = (
    "12. السائل وضّح سؤاله بالفعل: لا تطلب توضيحاً مرة أخرى. أجب من المصادر، "
    'أو اجعل status بقيمة "no_source" إذا كانت لا تجيب عنه.'
)
# Shown instead of a clarification question the model wrote partly in another
# language (e.g. an English word in the Arabic sentence).
FALLBACK_CLARIFICATION = "ممكن توضّح سؤالك أكتر؟ احكي باختصار إيه اللي حصل معاك."

# A Latin word (not a source label like "S1") inside a question shown to the
# client, such as "هل السؤال ي refer إلى …".
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{3,}")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!؟?؛:])\s+|\n+")
# A list number cut off from its item: "1." alone.
_BARE_ITEM_RE = re.compile(r"\d{1,2}\.")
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


def _sentences(text: str, max_chars: int) -> list[str]:
    """The text's sentences; a line ending in ":" stays with what it introduces.

    «على الترتيب التالي:» means nothing without its list, and the list rarely
    shares words with the question. Only the next sentence is joined (of a
    numbered list, the first item), and only if both fit in ``max_chars``. The
    article's first sentence is always kept, so with its list it may take half of
    ``max_chars`` at most: the rest is for what answers the question. A list
    number («1.») always stays with its item.
    """
    parts: list[str] = []
    for part in _SENTENCE_SPLIT_RE.split(text):
        part = (part or "").strip()
        if not part:
            continue
        if parts and _BARE_ITEM_RE.fullmatch(parts[-1]):
            parts[-1] += " " + part
        else:
            parts.append(part)
    joined: list[str] = []
    for part in parts:
        room = max_chars // 2 if len(joined) == 1 else max_chars
        if (
            joined
            and joined[-1].endswith(":")
            and len(joined[-1]) + 1 + len(part) <= room
        ):
            joined[-1] += " " + part
        else:
            joined.append(part)
    return joined


def focus_text(text: str, question: str, max_chars: int) -> str:
    """The parts of an article most related to the question, in article order.

    Text within ``max_chars`` is returned unchanged. Otherwise the first
    sentence (it names the subject) is kept, then the sentences sharing the most
    words with the question, until ``max_chars``. Skipped parts become " … ".

    Notes («(ملاحظة: …)») are always kept whole, on top of ``max_chars``: a note
    can say that a court struck the rule down.
    """
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1")
    body, notes = split_notes(text)
    if len(body) <= max_chars:
        return text
    return "\n".join([_focus_body(body, question, max_chars), *notes])


def _focus_body(text: str, question: str, max_chars: int) -> str:
    sentences = _sentences(text, max_chars)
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


def with_chat_rules(
    messages: list[LLMMessage],
    max_claims: int | None,
    allow_clarification: bool | None = None,
) -> list[LLMMessage]:
    """Add the chat's rules (short answer, clarifications) to the system message.

    ``allow_clarification``: None adds no clarification rule, True asks for
    clarifications only when really needed, False forbids them.
    The rules are fixed texts, so the start of the prompt stays identical
    between questions and the model server can reuse it.
    """
    rules: list[str] = []
    if max_claims is not None:
        rules.append(MAX_CLAIMS_RULE.format(n=max_claims))
    if allow_clarification is True:
        rules.append(CLARIFY_RARELY_RULE)
    elif allow_clarification is False:
        rules.append(NO_CLARIFICATION_RULE)
    if not rules:
        return messages
    extra = "\n".join(rules)
    if messages and messages[0].role == MessageRole.SYSTEM:
        return [LLMMessage.system(f"{messages[0].content}\n{extra}"), *messages[1:]]
    return [LLMMessage.system(extra), *messages]


def with_max_claims(
    messages: list[LLMMessage], max_claims: int | None
) -> list[LLMMessage]:
    """Only the short-answer rule (see ``with_chat_rules``)."""
    return with_chat_rules(messages, max_claims)


def lenient_answer(raw: str) -> LegalAnswer | None:
    """A refusal or clarification from output that failed the strict schema.

    Small models often add a stray field, e.g. an empty
    ``clarification_question`` next to ``"no_source"``. Answers with claims are
    recovered by the stream parser instead.
    """
    try:
        data = json.loads(raw.strip())
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    status = data.get("status")
    question = data.get("clarification_question")
    if status == AnswerStatus.NEEDS_CLARIFICATION.value:
        if isinstance(question, str) and question.strip() and "\x00" not in question:
            return LegalAnswer(
                status=AnswerStatus.NEEDS_CLARIFICATION,
                clarification_question=question.strip(),
            )
        return None
    if status == AnswerStatus.NO_SOURCE.value:
        return LegalAnswer(status=AnswerStatus.NO_SOURCE)
    return None


def chat_prompt_start(max_claims: int | None) -> list[LLMMessage]:
    """Messages starting exactly like every new chat question's prompt.

    The system message (rules, chat rules and JSON schema) is the same for
    every new question; the model server keeps what it has read of it, so
    reading it once at startup saves that time on the first real question.
    """
    messages = with_chat_rules(
        build_messages("تهيئة", SourceContext()), max_claims, allow_clarification=True
    )
    return _with_schema_instructions(messages, LegalAnswer)


def prompt_version(max_claims: int | None, source_chars: int | None) -> str:
    """Short fingerprint of everything that shapes an answer besides the sources.

    The prompt start (rules, chat rules, JSON schema), the article length the
    model reads and how articles are shortened. Saved answers are reused only
    under the same fingerprint, so changing a rule never serves answers written
    under the old one.
    """
    text = chat_prompt_start(max_claims)[0].content + f"|chars={source_chars}"
    text += f"|focus={FOCUS_VERSION}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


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
    allow_clarification: bool | None = None,
):
    """Answer from sources in one streamed model call (see the module docstring).

    Returns an ``AnswerOutcome`` like ``answer_from_sources(repair=False)``:
    one attempt; non-Arabic claims are dropped; unknown labels make a claim
    unsupported. If the model ends its answer with damaged JSON, the finished
    claims are the answer. If the provider fails partway, the answer fails, even
    after some claims: half of one is never shown as whole (SCRUM-487).
    ``allow_clarification`` (see ``with_chat_rules``): when False, a
    clarification request anyway becomes ``no_source``.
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

    messages = with_chat_rules(
        build_messages(text, focused_context(context, text, source_chars)),
        max_claims,
        allow_clarification,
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
    except BudgetExceededError:
        raise  # SCRUM-484: shown to the client as the stream's error event
    except Exception as exc:  # never raise to the caller
        kind, _transient = _classify_provider_error(exc)
        logger.warning("RAG stream failed: %s (%s)", kind.value, type(exc).__name__)
        failure = AnswerFailure(kind.value)
        claims.clear()  # half an answer is not an answer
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
            if not claims:
                answer = lenient_answer("".join(raw))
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
    if answer.status == AnswerStatus.NEEDS_CLARIFICATION:
        if allow_clarification is False:
            logger.info("RAG answer: clarification asked again, shown as no_source")
            answer = LegalAnswer(status=AnswerStatus.NO_SOURCE)
        elif language_problem(
            answer.clarification_question or ""
        ) or _LATIN_WORD_RE.search(answer.clarification_question or ""):
            answer = answer.model_copy(
                update={"clarification_question": FALLBACK_CLARIFICATION}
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
