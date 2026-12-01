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

from sqlalchemy.orm import Session

from app.db.models import Conversation, Message
from services.llm.provider import BaseLLMProvider
from services.rag.answer_cache import AnswerCache
from services.rag.chain import answer_question
from services.rag.presenter import AssistantReply, ReplyClaim, present_outcome
from services.rag.retrieval import PgVectorRetriever, QueryEmbedder
from services.rag.schemas import GroundedClaim
from services.rag.sources import SourceType

QA_CONVERSATION = "qa"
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


def _start(
    db: Session, user_id: uuid.UUID, conversation: Conversation | None, question: str
) -> uuid.UUID:
    """Create the conversation if needed and commit the client's question."""
    if conversation is None:
        conversation = Conversation(
            id=uuid.uuid4(), user_id=user_id, type=QA_CONVERSATION
        )
        db.add(conversation)
        db.flush()
    db.add(Message(conversation_id=conversation.id, sender="user", content=question))
    db.commit()
    return conversation.id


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
    conversation_id = _start(db, user_id, conversation, question)
    outcome = await answer_question(
        question,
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
    conversation_id = _start(db, user_id, conversation, question)
    yield {"type": "started", "conversation_id": str(conversation_id)}

    claims: asyncio.Queue[GroundedClaim] = asyncio.Queue()
    task = asyncio.create_task(
        answer_question(
            question,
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
