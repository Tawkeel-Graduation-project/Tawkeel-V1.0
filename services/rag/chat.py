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

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.db.models import Conversation, Message
from services.llm.provider import BaseLLMProvider
from services.rag.chain import answer_question
from services.rag.presenter import AssistantReply, present_outcome
from services.rag.retrieval import PgVectorRetriever, QueryEmbedder
from services.rag.sources import SourceType

QA_CONVERSATION = "qa"
SOURCE_TYPE_LABELS = {SourceType.LAW: "تشريع مصري", SourceType.RULING: "حكم قضائي"}


@dataclass(frozen=True)
class RagSettings:
    top_k: int
    max_distance: float | None
    min_score: float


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


async def ask(
    db: Session,
    *,
    user_id: uuid.UUID,
    conversation: Conversation | None,
    question: str,
    embedder: QueryEmbedder,
    provider: BaseLLMProvider,
    rag: RagSettings,
) -> tuple[Conversation, AssistantReply]:
    """Answer ``question`` in ``conversation`` (created when None).

    ``conversation`` must already be ownership-checked by the caller and be a
    ``qa`` conversation. Never raises for model or retrieval failures: they
    become a reply the client can read.
    """
    if conversation is None:
        conversation = Conversation(
            id=uuid.uuid4(), user_id=user_id, type=QA_CONVERSATION
        )
        db.add(conversation)
        db.flush()
    conversation_id = conversation.id
    db.add(Message(conversation_id=conversation_id, sender="user", content=question))
    db.commit()

    outcome = await answer_question(
        question,
        embedder=embedder,
        retriever=PgVectorRetriever(db),
        provider=provider,
        top_k=rag.top_k,
        max_distance=rag.max_distance,
        min_score=rag.min_score,
    )
    reply = present_outcome(outcome)
    db.add(
        Message(
            conversation_id=conversation_id,
            sender="assistant",
            content=reply_text(reply),
            citations=stored_citations(reply),
        )
    )
    db.commit()
    return conversation, reply
