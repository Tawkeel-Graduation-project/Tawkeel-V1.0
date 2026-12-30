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
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import anyio
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.db.models import Conversation, Message
from services.accounts.live import lock_live_user
from services.guest.sessions import (
    GuestSessionBusyError,
    GuestSessionEndedError,
    lock_open_session,
)
from services.llm.exceptions import LLMError
from services.llm.provider import BaseLLMProvider
from services.llm.redaction.scope import in_redaction_scope, redaction_context
from services.rag.answer_cache import AnswerCache
from services.rag.chain import MAX_QUESTION_CHARS, answer_question
from services.rag.presenter import (
    MESSAGES_AR,
    AssistantReply,
    ReplyClaim,
    ReplyKind,
    present_outcome,
)
from services.rag.retrieval import PgVectorRetriever, QueryEmbedder
from services.rag.schemas import GroundedClaim
from services.rag.sources import SourceType

logger = logging.getLogger(__name__)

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


def _start(
    db: Session,
    user_id: uuid.UUID | None,
    conversation: Conversation | None,
    question: str,
    guest_session_id: uuid.UUID | None = None,
) -> tuple[uuid.UUID, str | None, uuid.UUID]:
    """Create the conversation if needed and commit the client's question.

    A new conversation belongs to ``user_id`` or, for a guest (SCRUM-538), to
    ``guest_session_id``: exactly one of them. Raises GuestSessionEndedError,
    with nothing saved, if that session was claimed or deleted meanwhile, or
    GuestSessionBusyError if it stayed locked; AccountDeletedError if the user
    deleted their data meanwhile. Can wait for those locks, so async code runs it
    in a worker thread.

    Returns the conversation id, the combined question for the model when the
    question answers a clarification request (see ``clarified_question``), or
    None, and the question's message id (for ``_finish``).
    """
    if user_id is not None:
        lock_live_user(db, user_id)  # held until the commit below
    clarified = None
    if conversation is None:
        if (user_id is None) == (guest_session_id is None):
            raise ValueError("a conversation needs exactly one owner")
        if guest_session_id is not None:
            try:
                lock_open_session(db, guest_session_id)  # held until the commit below
            except (GuestSessionEndedError, GuestSessionBusyError):
                db.rollback()  # release the row now, not when the request ends
                raise
        conversation = Conversation(
            id=uuid.uuid4(),
            user_id=user_id,
            guest_session_id=guest_session_id,
            type=QA_CONVERSATION,
        )
        db.add(conversation)
        db.flush()
    else:
        clarified = clarified_question(db, conversation, question)
    asked = Message(
        id=uuid.uuid4(),
        conversation_id=conversation.id,
        sender="user",
        content=question,
    )
    db.add(asked)
    db.commit()
    return conversation.id, clarified, asked.id


def _finish(
    db: Session,
    conversation_id: uuid.UUID,
    question_id: uuid.UUID,
    reply: AssistantReply,
) -> None:
    """Save the reply right after its question: an answer finished after the
    client left and asked again still reads as the answer to its own question."""
    asked_at = select(Message.created_at).where(Message.id == question_id)
    db.add(
        Message(
            conversation_id=conversation_id,
            sender="assistant",
            content=reply_text(reply),
            citations=stored_citations(reply),
            created_at=func.coalesce(
                asked_at.scalar_subquery() + timedelta(microseconds=1), func.now()
            ),
        )
    )
    db.commit()


async def ask(
    db: Session,
    *,
    user_id: uuid.UUID | None = None,
    guest_session_id: uuid.UUID | None = None,
    conversation: Conversation | None,
    question: str,
    embedder: QueryEmbedder,
    provider: BaseLLMProvider,
    rag: RagSettings,
    cache: AnswerCache | None = None,
) -> tuple[uuid.UUID, AssistantReply]:
    """Answer ``question`` in ``conversation`` (created when None).

    ``conversation`` must already be ownership-checked by the caller and be a
    ``qa`` conversation. A new one is owned by ``user_id``, or by
    ``guest_session_id`` for a guest (SCRUM-538): the same path either way.
    Never raises for model or retrieval failures: they become a reply the
    client can read. Raises GuestSessionEndedError when a new chat's guest
    session was claimed or deleted meanwhile (SCRUM-544), and
    GuestSessionBusyError when that session stayed locked.
    Returns (conversation id, reply).
    """
    conversation_id, clarified, question_id = await run_in_threadpool(
        _start, db, user_id, conversation, question, guest_session_id
    )
    answering = answer_question(
        clarified or question,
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
    # SCRUM-532: this conversation's placeholders for every model call.
    outcome = await in_redaction_scope("conversation", conversation_id, answering)
    reply = present_outcome(outcome)
    _finish(db, conversation_id, question_id, reply)
    return conversation_id, reply


def stream_error_event(exc: BaseException) -> dict[str, Any]:
    """The last event of a stream that failed: a short Arabic message only.

    ``{"type": "error", "error": {"code", "message_ar", "retryable"}}``; the
    raw error never reaches the client.
    """
    known = exc if isinstance(exc, LLMError) else LLMError()
    return {
        "type": "error",
        "error": {
            "code": known.code,
            "message_ar": known.message_ar,
            "retryable": known.retryable,
        },
    }


def _saved_kind(task: asyncio.Task[AssistantReply]) -> ReplyKind | None:
    """What a finished answer was saved as; None when nothing was saved."""
    if task.cancelled():
        return None
    if (exc := task.exception()) is not None:
        logger.error("Answer failed after the client left (%s)", type(exc).__name__)
        return None
    return task.result().kind


async def ask_stream(
    db: Session,
    *,
    user_id: uuid.UUID | None = None,
    guest_session_id: uuid.UUID | None = None,
    conversation: Conversation | None,
    question: str,
    embedder: QueryEmbedder,
    provider: BaseLLMProvider,
    rag: RagSettings,
    cache: AnswerCache | None = None,
    on_left: Callable[[ReplyKind | None, uuid.UUID], Any] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Like ``ask``, but yields the answer while it is being written (SCRUM-462).

    1. ``{"type": "started", "conversation_id"}`` right away;
    2. ``{"type": "claim", "claim": ReplyClaim}`` for each sentence as soon as
       the model finishes it and it is checked against the sources (all at
       once for a saved answer); none for a refusal or a failure;
    3. ``{"type": "reply", "reply": AssistantReply}`` at the end: the final
       answer with its citations, which replaces the sentences shown so far.

    A client that leaves before the first ``claim`` stops the model call and
    nothing is saved. After a ``claim`` the question stays charged, so the
    answer is still finished and saved, with its citations: the client finds
    it in the conversation. ``on_left`` then gets the kind of the saved reply,
    or None, and the conversation id (SCRUM-542).

    Model failures end in a ``reply`` with a notice. Anything that still
    escapes is turned by the endpoint into ``stream_error_event``, except
    GuestSessionEndedError and GuestSessionBusyError (see ``ask``), raised
    before the first event.
    """
    conversation_id, clarified, question_id = await run_in_threadpool(
        _start, db, user_id, conversation, question, guest_session_id
    )
    yield {"type": "started", "conversation_id": str(conversation_id)}

    claims: asyncio.Queue[GroundedClaim] = asyncio.Queue()

    async def answer() -> AssistantReply:
        outcome = await answer_question(
            clarified or question,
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
        reply = present_outcome(outcome)
        _finish(db, conversation_id, question_id, reply)
        return reply

    task = asyncio.create_task(
        answer(),
        context=redaction_context("conversation", conversation_id),  # SCRUM-532
    )

    def claim_event(claim: GroundedClaim) -> dict[str, Any]:
        shown = ReplyClaim(
            text=claim.text, source_ids=claim.source_ids, supported=claim.supported
        )
        return {"type": "claim", "claim": shown.model_dump(mode="json")}

    left, sent = True, False
    try:
        while not task.done():
            waiter = asyncio.ensure_future(claims.get())
            done, _ = await asyncio.wait(
                {waiter, task}, return_when=asyncio.FIRST_COMPLETED
            )
            if waiter in done:
                sent = True  # before the yield, as the route does
                yield claim_event(waiter.result())
            else:
                waiter.cancel()
        while not claims.empty():  # sentences finished just before the end
            sent = True
            yield claim_event(claims.get_nowait())
        left = False
        reply = task.result()
    finally:
        if left:
            if not sent:  # nothing was shown: stop the model call
                task.cancel()
            # Wait for it either way: a retrieval thread may still hold ``db``,
            # which is used next to settle the credit (SCRUM-542). Shielded,
            # so anyio doesn't cancel the wait again on every tick (a busy
            # loop); a plain cancel meanwhile is dropped. The one that brought
            # us here is still raised.
            while not task.done():
                try:
                    with anyio.CancelScope(shield=True):
                        await asyncio.wait({task})
                except asyncio.CancelledError:
                    pass
            kind = _saved_kind(task)
            if on_left is not None:
                on_left(kind, conversation_id)
    yield {"type": "reply", "reply": reply.model_dump(mode="json")}
