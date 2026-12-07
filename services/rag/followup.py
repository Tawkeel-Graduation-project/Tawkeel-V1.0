"""Rewrite a follow-up question into a standalone one before retrieval (SCRUM-573).

A follow-up such as «وإذا كان العقد شفهي؟» means nothing to the retriever on
its own: the topic is in the earlier question. Before the chain embeds the
question, the chat turns it into one standalone question.

Hybrid, so a new question costs nothing extra:

1. ``looks_like_followup`` (rules, no model): only a message that depends on
   the earlier turns is rewritten: a short message, one that opens like a
   follow-up («و…», «طب», «ولو», «ماذا لو», «بالنسبة»), or one that points
   back («ده», «كده», «في الحالة دي», «نفس»).
2. One short model call writes the standalone question from the last
   exchanges (``rewrite_followup``).
3. If that call fails, times out or returns something that is not a single
   question, the earlier question and the follow-up are searched together
   (``joined_query``), so a follow-up never loses its topic.

Only the query sent to the chain changes: the client's message is stored in
their own words. No question text is logged.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from services.llm.models import LLMMessage, LLMParameters
from services.llm.provider import BaseLLMProvider

logger = logging.getLogger(__name__)

# A follow-up this short almost always leans on the earlier question.
SHORT_FOLLOWUP_WORDS = 5
# Up to this length, a weak opener or a pointer word marks a follow-up; a
# longer message usually carries its own context («لو اتفصلت من الشغل…»).
MEDIUM_FOLLOWUP_WORDS = 12
# How many earlier client questions the rewrite sees (chained follow-ups).
CONTEXT_QUESTIONS = 2
# Earlier answers are cut to this many characters in the rewrite prompt.
ANSWER_CONTEXT_CHARS = 400
# A rewrite longer than this is an answer or an essay, not a question.
MAX_REWRITE_CHARS = 300
REWRITE_MAX_TOKENS = 120

_ARABIC_LETTER = re.compile(r"[\u0621-\u064A]")
_DIACRITICS = re.compile(r"[\u064B-\u0652\u0640]")
_WORD = re.compile(r"[\u0621-\u064A\w]+")

# Openers that continue the conversation at any length (Egyptian and MSA).
# A leading conjunction و («وإذا», «ولو», «والتعويض») is checked separately.
_STRONG_OPENERS = (
    "طب",
    "طيب",
    "ماذا لو",
    "ايه لو",
    "إيه لو",
    "بالنسبة",
    "بالنسبه",
    "أما",
    "اما",
)
# Openers that also start standalone questions, so only short messages count.
_WEAK_OPENERS = ("لو", "في حالة", "في حاله", "حتى لو", "حتي لو", "يعني", "بس")
# Words that point back to something said earlier (short messages only).
_POINTERS = frozenset(
    {
        "ده",
        "دي",
        "دا",
        "كده",
        "كدا",
        "دول",
        "ذلك",
        "هذا",
        "هذه",
        "هذي",
        "نفس",
        "برضه",
        "برضو",
        "كمان",
        "أيضا",
        "ايضا",
        "كذلك",
    }
)

REWRITE_SYSTEM_PROMPT = (
    "أنت تعيد صياغة سؤال متابعة في محادثة قانونية حتى يُبحث به في نصوص القانون. "
    "اكتب سؤالاً واحداً مستقلاً يُفهم وحده دون المحادثة، يجمع موضوع الأسئلة "
    "السابقة مع السؤال الجديد. لا تجب عن السؤال، ولا تضف وقائع لم يذكرها "
    "السائل. إن كان السؤال الجديد مستقلاً بالفعل فأعده كما هو. "
    "اكتب السؤال فقط في سطر واحد، دون أي شرح."
)


class RewriteMethod(StrEnum):
    """How the query for the chain was made."""

    STANDALONE = "standalone"  # no earlier question, or not a follow-up
    MODEL = "model"  # the model's standalone question
    JOINED = "joined"  # model unavailable: earlier question + follow-up


@dataclass(frozen=True)
class Turn:
    """One earlier message of the conversation, oldest first in a history."""

    sender: str  # "user" or "assistant"
    content: str


@dataclass(frozen=True)
class RewriteResult:
    query: str
    method: RewriteMethod


def _normalize(text: str) -> str:
    text = _DIACRITICS.sub("", text)
    return re.sub("[أإآ]", "ا", text).strip()


def _words(text: str) -> list[str]:
    return _WORD.findall(_normalize(text))


def _opens_with(words: list[str], openers: tuple[str, ...]) -> bool:
    text = " ".join(words)
    return any(
        text == (n := _normalize(o)) or text.startswith(n + " ") for o in openers
    )


def looks_like_followup(question: str) -> bool:
    """True when ``question`` probably depends on the earlier turns."""
    words = _words(question)
    if not words:
        return False
    if len(words) <= SHORT_FOLLOWUP_WORDS:
        return True
    if _opens_with_waw(words[0]) or _opens_with(words, _STRONG_OPENERS):
        return True
    if len(words) > MEDIUM_FOLLOWUP_WORDS:
        return False
    pointers = {_normalize(p) for p in _POINTERS}
    return _opens_with(words, _WEAK_OPENERS) or any(w in pointers for w in words)


# Common words that start with و as a root letter, not the conjunction.
_WAW_ROOT_PREFIXES = (
    "وصل",
    "وقع",
    "وقت",
    "وظيف",
    "وزار",
    "ورث",
    "ورق",
    "وفا",
    "وفي",
    "وثيق",
    "وكيل",
    "وكال",
    "ولاد",
    "ولد",
    "وضع",
    "وجود",
    "واجب",
    "وعد",
    "وصي",
    "وقف",
    "والد",
    "واحد",
    "واقع",
)
_WAW_FOLLOWERS = (
    "اذا",
    "لو",
    "ماذا",
    "ما",
    "هل",
    "ايه",
    "إيه",
    "ان",
    "ال",
    "في",
    "بالنسب",
    "كمان",
    "طب",
    "لكن",
    "بعد",
    "قبل",
    "مين",
    "امت",
    "ازا",
    "ليه",
    "لما",
)


def _opens_with_waw(word: str) -> bool:
    if len(word) < 2 or not word.startswith("و"):
        return False
    if word.startswith(_WAW_ROOT_PREFIXES):
        return False
    rest = word[1:]
    return rest.startswith(tuple(_normalize(f) for f in _WAW_FOLLOWERS))


def previous_questions(history: Sequence[Turn]) -> list[str]:
    """The client's earlier questions in ``history``, oldest first."""
    return [
        t.content.strip() for t in history if t.sender == "user" and t.content.strip()
    ]


def joined_query(question: str, history: Sequence[Turn], max_chars: int) -> str:
    """The earlier question and the follow-up together (the fallback query)."""
    earlier = previous_questions(history)
    if not earlier:
        return question
    room = max_chars - len(question) - 1
    if room < 20:
        return question
    return f"{earlier[-1][-room:]} {question}"


def build_rewrite_messages(question: str, history: Sequence[Turn]) -> list[LLMMessage]:
    """The prompt: the last exchanges, then the follow-up."""
    lines = []
    for turn in history:
        text = turn.content.strip()
        if not text:
            continue
        if turn.sender == "user":
            lines.append(f"السائل: {text}")
        else:
            lines.append(f"المساعد: {text[:ANSWER_CONTEXT_CHARS]}")
    conversation = "\n".join(lines)
    return [
        LLMMessage.system(REWRITE_SYSTEM_PROMPT),
        LLMMessage.user(
            f"المحادثة السابقة:\n{conversation}\n\n"
            f"السؤال الجديد: {question}\n\nالسؤال المستقل:"
        ),
    ]


_LABEL = re.compile(r"^(?:السؤال المستقل|السؤال|سؤال)\s*[:：]\s*")


def clean_rewrite(text: str, question: str, history: Sequence[Turn]) -> str | None:
    """The model's question if it is one usable standalone question, else None."""
    lines = [line.strip() for line in (text or "").strip().splitlines() if line.strip()]
    if not lines:
        return None
    candidate = _LABEL.sub("", lines[0]).strip().strip("\"'«»“”").strip()
    if not candidate or len(candidate) > MAX_REWRITE_CHARS:
        return None
    if not _ARABIC_LETTER.search(candidate) or any(c in candidate for c in "{}<>"):
        return None
    # The rewrite must keep what the client asked now: at least one of the
    # follow-up's words that is not a filler or a pointer.
    own = {
        w
        for w in _words(question)
        if len(w) >= 3 and w not in {_normalize(p) for p in _POINTERS}
    }
    said = set(_words(candidate))
    if own and not any(w in s or s in w for w in own for s in said if len(s) >= 3):
        return None
    return candidate


async def rewrite_followup(
    question: str,
    history: Sequence[Turn],
    *,
    provider: BaseLLMProvider,
    timeout_seconds: float,
    max_chars: int,
) -> RewriteResult:
    """The query to retrieve with for ``question``. Never raises.

    ``history`` holds the earlier messages, oldest first (the current
    question is not in it).
    """
    if not previous_questions(history) or not looks_like_followup(question):
        return RewriteResult(question, RewriteMethod.STANDALONE)

    started = time.perf_counter()
    try:
        response = await asyncio.wait_for(
            provider.agenerate(
                build_rewrite_messages(question, history),
                LLMParameters(temperature=0.0, max_tokens=REWRITE_MAX_TOKENS),
            ),
            timeout=timeout_seconds,
        )
        rewritten = clean_rewrite(response.content, question, history)
    except Exception as exc:  # never raise to the chat
        logger.warning(
            "Follow-up rewrite failed: %s (rewrite_ms=%d)",
            type(exc).__name__,
            round((time.perf_counter() - started) * 1000),
        )
        rewritten = None

    ms = round((time.perf_counter() - started) * 1000)
    if rewritten is None or len(rewritten) > max_chars:
        logger.info("Follow-up rewrite: joined fallback (rewrite_ms=%d)", ms)
        return RewriteResult(
            joined_query(question, history, max_chars), RewriteMethod.JOINED
        )
    logger.info("Follow-up rewrite: model (rewrite_ms=%d)", ms)
    return RewriteResult(rewritten, RewriteMethod.MODEL)
