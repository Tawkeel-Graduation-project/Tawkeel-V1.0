"""The legal assistant chat: answer from sources and keep the conversation (SCRUM-461).

``ask`` stores the client's question, answers it with the RAG chain
(``answer_question`` -> ``present_outcome``) and stores the assistant's reply,
in a ``qa`` conversation owned by the client. "Request a Lawyer" then starts
the intake from this saved, trusted conversation (SCRUM-331) instead of a
transcript sent by the browser.

The question is committed before the model call, so it is kept even if
answering fails, and no transaction is held during the slow call.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Conversation, Message
from services.llm.provider import BaseLLMProvider
from services.rag.answer_cache import AnswerCache
from services.rag.chain import MAX_QUESTION_CHARS, answer_question
from services.rag.followup import CONTEXT_QUESTIONS, Turn, rewrite_followup
from services.rag.presenter import (
    MESSAGES_AR,
    AssistantReply,
    ReplyClaim,
    present_outcome,
)
from services.rag.retrieval import PgVectorRetriever, QueryEmbedder
from services.rag.schemas import GroundedClaim
from services.rag.sources import SourceType

QA_CONVERSATION = "qa"
_NOTICE_TEXTS = frozenset(str(text) for text in MESSAGES_AR.values())
SOURCE_TYPE_LABELS = {SourceType.LAW: "تشريع مصري", SourceType.RULING: "حكم قضائي"}


@dataclass(frozen=True)
class RagSettings:
    top_k: int
    max_distance: float | None
    min_score: float
    # False: one model attempt, wrong citations marked "unsupported" instead
    # of a second full generation (much faster on a CPU). See answer_from_sources.
    repair: bool = True
    # Chat speed-ups (services/rag/fast.py): at most this many claims, and each
    # article cut to the parts closest to the question for the prompt.
    max_claims: int | None = None
    source_chars: int | None = None
    # SCRUM-573: rewrite a follow-up into a standalone question before
    # retrieval (services/rag/followup.py), giving the model this long.
    rewrite_followups: bool = False
    followup_timeout_seconds: float = 20.0

    @classmethod
    def for_chat(cls, settings: Any) -> RagSettings:
        """The chat's settings from ``app.core.config.Settings``."""
        return cls(
            top_k=settings.rag_chat_top_k,
            max_distance=settings.rag_max_distance,
            min_score=settings.retrieval_min_score,
            repair=settings.rag_repair_answers,
            max_claims=settings.rag_chat_max_claims,
            source_chars=settings.rag_chat_source_chars,
            rewrite_followups=settings.rag_followup_rewrite,
            followup_timeout_seconds=settings.rag_followup_timeout_seconds,
        )


def reply_text(reply: AssistantReply) -> str:
    """What is stored as the assistant message's text."""
    if reply.claims:
        return "\n".join(claim.text for claim in reply.claims)
    if reply.clarification_question:
        return reply.clarification_question
    return reply.notice.message_ar if reply.notice else ""


def _article_label(number: str | None) -> str | None:
    if not number:
        return None
    return number if number.startswith(("المادة", "مادة")) else f"المادة {number}"


def stored_citations(reply: AssistantReply) -> list[dict[str, Any]]:
    """Citations in the shape the chat UI and the intake snapshot use.

    ``id`` is the source label the claims cite (``claim.source_ids``).
    """
    return [
        {
            "id": c.label,
            "sourceType": SOURCE_TYPE_LABELS.get(c.source_type, str(c.source_type)),
            "sourceName": c.source_name,
            "articleNumber": _article_label(c.article_number),
            "text": c.excerpt,
            **({"url": c.url} if c.url else {}),
        }
        for c in reply.citations
    ]


def _is_clarification(message: Message) -> bool:
    """An assistant message that asked the client to clarify.

    Answers always have citations and every other reply stores one of the
    fixed notice texts, so a citation-less text that is not a notice is a
    clarification question.
    """
    return (
        message.sender == "assistant"
        and not message.citations
        and bool(message.content.strip())
        and message.content not in _NOTICE_TEXTS
    )


def clarified_question(
    db: Session, conversation: Conversation, answer: str
) -> str | None:
    """The question to answer when ``answer`` replies to a clarification request.

    If the assistant's last message asked for a clarification, the client's
    previous question, that request and ``answer`` go to the model together,
    so the answer is not read as a new, unrelated question. None otherwise.
    """
    last = list(
        db.scalars(
            select(Message)
            .where(Message.conversation_id == conversation.id)
            .order_by(Message.created_at.desc())
            .limit(2)
        )
    )
    if len(last) < 2:
        return None
    reply, asked = last
    if asked.sender != "user" or not _is_clarification(reply):
        return None
    tail = f"\nسؤال المساعد: {reply.content}\nرد السائل: {answer}"
    room = MAX_QUESTION_CHARS - len(tail)
    if room < 20:
        return None
    return asked.content[:room] + tail


def conversation_history(db: Session, conversation: Conversation) -> list[Turn]:
    """The last exchanges of ``conversation``, oldest first (SCRUM-573).

    Read before the new question is added, so it holds only earlier messages.
    """
    latest = db.scalars(
        select(Message)
        .where(Message.conversation_id == conversation.id)
        .order_by(Message.created_at.desc())
        .limit(CONTEXT_QUESTIONS * 2)
    )
    turns = [
        Turn(sender=m.sender, content=m.content)
        for m in latest
        if m.sender in ("user", "assistant")
        and not (m.sender == "assistant" and m.content in _NOTICE_TEXTS)
    ]
    return list(reversed(turns))


@dataclass(frozen=True)
class _Started:
    conversation_id: uuid.UUID
    # The question with the clarification exchange, when it answers one.
    clarified: str | None
    # Earlier messages, for rewriting a follow-up (empty for a new chat).
    history: list[Turn]


def _start(
    db: Session, user_id: uuid.UUID, conversation: Conversation | None, question: str
) -> _Started:
    """Create the conversation if needed and commit the client's question.

    Also returns, when the question answers a clarification request, the
    combined question for the model (see ``clarified_question``), and
    otherwise the earlier messages (see ``conversation_history``).
    """
    clarified = None
    history: list[Turn] = []
    if conversation is None:
        conversation = Conversation(
            id=uuid.uuid4(), user_id=user_id, type=QA_CONVERSATION
        )
        db.add(conversation)
        db.flush()
    else:
        clarified = clarified_question(db, conversation, question)
        if clarified is None:
            history = conversation_history(db, conversation)
    db.add(Message(conversation_id=conversation.id, sender="user", content=question))
    db.commit()
    return _Started(conversation.id, clarified, history)


async def _query(
    started: _Started, question: str, provider: BaseLLMProvider, rag: RagSettings
) -> str:
    """What the chain answers: the clarified question, the standalone rewrite
    of a follow-up (SCRUM-573), or the question itself."""
    if started.clarified:
        return started.clarified
    if not rag.rewrite_followups or not started.history:
        return question
    result = await rewrite_followup(
        question,
        started.history,
        provider=provider,
        timeout_seconds=rag.followup_timeout_seconds,
        max_chars=MAX_QUESTION_CHARS,
    )
    return result.query


def _finish(db: Session, conversation_id: uuid.UUID, reply: AssistantReply) -> None:
    db.add(
        Message(
            conversation_id=conversation_id,
            sender="assistant",
            content=reply_text(reply),
            citations=stored_citations(reply),
        )
    )
    db.commit()


async def ask(
    db: Session,
    *,
    user_id: uuid.UUID,
    conversation: Conversation | None,
    question: str,
    embedder: QueryEmbedder,
    provider: BaseLLMProvider,
    rag: RagSettings,
    cache: AnswerCache | None = None,
) -> tuple[uuid.UUID, AssistantReply]:
    """Answer ``question`` in ``conversation`` (created when None).

    ``conversation`` must already be ownership-checked by the caller and be a
    ``qa`` conversation. Never raises for model or retrieval failures: they
    become a reply the client can read. Returns (conversation id, reply).
    """
    started = _start(db, user_id, conversation, question)
    conversation_id, clarified = started.conversation_id, started.clarified
    outcome = await answer_question(
        await _query(started, question, provider, rag),
        embedder=embedder,
        retriever=PgVectorRetriever(db),
        provider=provider,
        top_k=rag.top_k,
        max_distance=rag.max_distance,
        min_score=rag.min_score,
        repair=rag.repair,
        max_claims=rag.max_claims,
        source_chars=rag.source_chars,
        cache=cache,
        # One clarification at most: never ask again after the client clarified.
        allow_clarification=clarified is None,
    )
    reply = present_outcome(outcome)
    _finish(db, conversation_id, reply)
    return conversation_id, reply


async def ask_stream(
    db: Session,
    *,
    user_id: uuid.UUID,
    conversation: Conversation | None,
    question: str,
    embedder: QueryEmbedder,
    provider: BaseLLMProvider,
    rag: RagSettings,
    cache: AnswerCache | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Like ``ask``, but yields the answer while it is being written (SCRUM-462).

    1. ``{"type": "started", "conversation_id"}`` right away;
    2. ``{"type": "claim", "claim": ReplyClaim}`` for each sentence as soon as
       the model finishes it and it is checked against the sources (all at
       once for a saved answer); none for a refusal or a failure;
    3. ``{"type": "reply", "reply": AssistantReply}`` at the end: the final
       answer with its citations, which replaces the sentences shown so far.
    """
    started = _start(db, user_id, conversation, question)
    conversation_id, clarified = started.conversation_id, started.clarified
    yield {"type": "started", "conversation_id": str(conversation_id)}

    query = await _query(started, question, provider, rag)
    claims: asyncio.Queue[GroundedClaim] = asyncio.Queue()
    task = asyncio.create_task(
        answer_question(
            query,
            embedder=embedder,
            retriever=PgVectorRetriever(db),
            provider=provider,
            top_k=rag.top_k,
            max_distance=rag.max_distance,
            min_score=rag.min_score,
            repair=rag.repair,
            max_claims=rag.max_claims,
            source_chars=rag.source_chars,
            on_claim=claims.put_nowait,
            cache=cache,
            allow_clarification=clarified is None,
        )
    )

    def claim_event(claim: GroundedClaim) -> dict[str, Any]:
        shown = ReplyClaim(
            text=claim.text, source_ids=claim.source_ids, supported=claim.supported
        )
        return {"type": "claim", "claim": shown.model_dump(mode="json")}

    try:
        while not task.done():
            waiter = asyncio.ensure_future(claims.get())
            done, _ = await asyncio.wait(
                {waiter, task}, return_when=asyncio.FIRST_COMPLETED
            )
            if waiter in done:
                yield claim_event(waiter.result())
            else:
                waiter.cancel()
        while not claims.empty():  # sentences finished just before the end
            yield claim_event(claims.get_nowait())
        outcome = task.result()
    finally:
        if not task.done():  # client went away: stop the model call
            task.cancel()
    reply = present_outcome(outcome)
    _finish(db, conversation_id, reply)
    yield {"type": "reply", "reply": reply.model_dump(mode="json")}
