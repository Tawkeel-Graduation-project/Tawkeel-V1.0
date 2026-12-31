"""Guest access to the legal assistant (SCRUM-491, 555, 538).

``POST /guest/session`` (Turnstile + rate limits) returns an opaque bearer
token. With it a guest accepts the guest notice once per session and asks the
legal assistant through the same code as clients (``services.rag.chat``,
including redaction). Guests only ever see their own session's
conversations; every user route rejects the guest token. ``POST /guest/claim``
moves them into the account the guest signed up for or logged into (SCRUM-544).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import datetime, timedelta

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
    status,
)
from pydantic import BaseModel, ConfigDict, Field
from services.guest.claim import claim_guest_session
from services.guest.sessions import (
    GuestSessionBusyError,
    GuestSessionEndedError,
    accept_notice,
    create_session,
    notice_accepted,
)
from services.legal.registry import CURRENT, GUEST_NOTICE, StaleVersionError
from services.llm.exceptions import BudgetExceededError, LLMError
from services.llm.fallback import degraded_fields, track_degraded
from services.llm.provider import BaseLLMProvider
from services.llm.usage import CHAT, bind_usage, check_budget
from services.rag.answer_cache import AnswerCache
from services.rag.chat import QA_CONVERSATION, ask, ask_stream
from services.rag.retrieval import QueryEmbedder
from services.security.captcha import (
    CaptchaVerificationError,
    CaptchaVerifier,
    TurnstileVerifier,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.ai_rate_limit import AIRateLimiter
from app.auth.dependencies import require_client
from app.auth.guest_abuse import (
    GUEST_RATE_LIMIT_MESSAGE_AR,
    GuestAbuseLimiter,
    get_claim_failure_limiter,
    get_guest_abuse_limiter,
)
from app.client.router import (
    _rag_settings,
    chat_stream_error,
    chat_stream_response,
    get_answer_cache,
    get_chat_embedder,
    get_chat_provider,
)
from app.client.schemas import ChatRequest, ChatResponse
from app.core.config import Settings, get_settings
from app.core.error_tracking import report_error
from app.core.timestamps import UTCDateTime
from app.credits.charging import QuestionCharge
from app.db.models import Conversation, GuestSession, User
from app.db.session import get_db
from app.guest.dependencies import (
    get_guest_session,
    guest_session_busy,
    guest_session_invalid,
    require_guest_notice,
)
from app.guest.quota import get_guest_question_charge

logger = logging.getLogger(__name__)

router = APIRouter()


class GuestSessionStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_id: str = Field(min_length=8, max_length=128)
    captcha_token: str | None = Field(default=None, max_length=4096)


class GuestNotice(BaseModel):
    """The guest notice this session must accept (text: GET /legal/guest_notice)."""

    version: str
    accepted: bool


class GuestSessionStartResponse(BaseModel):
    guest_token: str
    token_type: str = "bearer"
    # Absolute lifetime in seconds; the session also ends after
    # idle_timeout_seconds without a request.
    expires_in: int
    idle_timeout_seconds: int
    notice: GuestNotice


class GuestSessionResponse(BaseModel):
    expires_at: UTCDateTime
    last_active_at: UTCDateTime
    idle_timeout_seconds: int
    notice: GuestNotice


class AcceptGuestNoticeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = Field(min_length=1, max_length=64)


class GuestClaimResponse(BaseModel):
    conversations_moved: int


class GuestConversationResponse(BaseModel):
    id: uuid.UUID
    type: str
    created_at: UTCDateTime

    model_config = ConfigDict(from_attributes=True)


def get_captcha_verifier(
    settings: Settings = Depends(get_settings),
) -> CaptchaVerifier | None:
    if not settings.turnstile_enabled:
        return None
    if settings.turnstile_secret_key is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="CAPTCHA verification is not configured",
        )
    return TurnstileVerifier(
        secret_key=settings.turnstile_secret_key.get_secret_value(),
        verify_url=settings.turnstile_verify_url,
        expected_hostname=settings.turnstile_expected_hostname,
    )


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _notice(session: GuestSession) -> GuestNotice:
    return GuestNotice(version=CURRENT[GUEST_NOTICE], accepted=notice_accepted(session))


def _session_response(
    session: GuestSession, settings: Settings
) -> GuestSessionResponse:
    expires_at: datetime = session.expires_at
    return GuestSessionResponse(
        expires_at=expires_at,
        last_active_at=session.last_active_at,
        idle_timeout_seconds=settings.guest_session_idle_minutes * 60,
        notice=_notice(session),
    )


@router.post(
    "/session",
    response_model=GuestSessionStartResponse,
    status_code=status.HTTP_201_CREATED,
)
def start_guest_session(
    payload: GuestSessionStartRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    limiter: GuestAbuseLimiter = Depends(get_guest_abuse_limiter),
    verifier: CaptchaVerifier | None = Depends(get_captcha_verifier),
) -> GuestSessionStartResponse:
    """Start an anonymous guest session after rate-limit and CAPTCHA checks."""
    ip = _client_ip(request)
    retry_after = limiter.check_session_start(ip=ip, device_id=payload.device_id)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "rate_limited",
                "message_ar": ("محاولات كثيرة لبدء جلسة زائر. حاول مرة أخرى بعد قليل."),
                "retryable": True,
            },
            headers={"Retry-After": str(retry_after)},
        )

    if verifier is not None:
        try:
            verifier.verify(payload.captcha_token or "", remote_ip=ip)
        except CaptchaVerificationError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "captcha_failed",
                    "message_ar": (
                        "تعذّر التحقق من أنك لست برنامجاً آلياً. حاول مرة أخرى."
                    ),
                    "retryable": True,
                },
            ) from exc

    ttl = settings.guest_session_ttl_seconds
    session, token = create_session(
        db, device_id=payload.device_id, ttl=timedelta(seconds=ttl)
    )
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return GuestSessionStartResponse(
        guest_token=token,
        expires_in=ttl,
        idle_timeout_seconds=settings.guest_session_idle_minutes * 60,
        notice=_notice(session),
    )


@router.get("/session", response_model=GuestSessionResponse)
def get_guest_session_status(
    session: GuestSession = Depends(get_guest_session),
    settings: Settings = Depends(get_settings),
) -> GuestSessionResponse:
    """The caller's session: when it ends, and whether the notice is accepted."""
    return _session_response(session, settings)


@router.post("/notice", response_model=GuestSessionResponse)
def accept_guest_notice(
    payload: AcceptGuestNoticeRequest,
    db: Session = Depends(get_db),
    session: GuestSession = Depends(get_guest_session),
    settings: Settings = Depends(get_settings),
) -> GuestSessionResponse:
    """Accept the guest notice the guest was shown (GET /legal/guest_notice).
    409 ``stale_version`` with the current version if it is not current."""
    try:
        accept_notice(db, session, payload.version)
    except StaleVersionError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "stale_version", "versions": exc.versions},
        ) from exc
    return _session_response(session, settings)


@router.post("/claim", response_model=GuestClaimResponse)
def claim_guest_chats(
    x_guest_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
    settings: Settings = Depends(get_settings),
    failures: AIRateLimiter = Depends(get_claim_failure_limiter),
) -> GuestClaimResponse:
    """Move the guest's conversations into the signed-in client's account and
    end the guest session (SCRUM-544). Needs both credentials: the user's JWT
    in ``Authorization`` and the guest token in ``X-Guest-Token``.

    Safe to repeat. One 401 ``guest_session_invalid`` for a guest token that is
    missing, unknown, expired, idle or claimed by another user. Works before
    the user accepts updated terms, so the guest session can't expire meanwhile.

    429 after too many of those from one user, whatever the token: a 401 would
    tell the frontend to throw away a guest session that may still be good.
    Counted per user, so nobody can block others behind the same IP.
    """
    user_key = f"guest-claim-user:{current_user.id}"
    retry_after = failures.retry_after(user_key)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "rate_limited",
                "message_ar": GUEST_RATE_LIMIT_MESSAGE_AR,
                "retryable": True,
            },
            headers={"Retry-After": str(retry_after)},
        )
    moved = claim_guest_session(
        db,
        x_guest_token or "",
        user_id=current_user.id,
        idle=timedelta(minutes=settings.guest_session_idle_minutes),
    )
    if moved is None:
        # Release the session row now: the 401 is sent before get_db closes.
        db.rollback()
        failures.check(user_key)  # only failed claims count
        raise guest_session_invalid()
    db.commit()
    return GuestClaimResponse(conversations_moved=len(moved))


def _own_conversation(
    db: Session, session: GuestSession, conversation_id: uuid.UUID
) -> Conversation:
    """This session's conversation, else 404 (another session's conversation
    looks exactly like one that does not exist)."""
    conversation = db.scalar(
        select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.guest_session_id == session.id,
        )
    )
    if conversation is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found"
        )
    return conversation


def _chat_conversation(
    db: Session, session: GuestSession, payload: ChatRequest
) -> Conversation | None:
    if payload.conversation_id is None:
        return None
    conversation = _own_conversation(db, session, payload.conversation_id)
    if conversation.type != QA_CONVERSATION:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Only a legal Q&A conversation can be continued here",
        )
    return conversation


@router.post("/chat", response_model=ChatResponse)
async def ask_legal_assistant_as_guest(
    payload: ChatRequest,
    db: Session = Depends(get_db),
    session: GuestSession = Depends(require_guest_notice),
    settings: Settings = Depends(get_settings),
    provider: BaseLLMProvider = Depends(get_chat_provider),
    embedder: QueryEmbedder = Depends(get_chat_embedder),
    cache: AnswerCache | None = Depends(get_answer_cache),
    credit: QuestionCharge = Depends(get_guest_question_charge),
) -> ChatResponse:
    """Same as ``POST /client/chat``, for a guest who accepted the notice. Costs
    one of the session's free questions (SCRUM-542)."""
    conversation = _chat_conversation(db, session, payload)
    usage_id = str(session.id)
    check_budget(guest_session_id=usage_id, purpose=CHAT)
    credit.charge(conversation.id if conversation else None)
    try:
        with track_degraded() as degraded:  # SCRUM-487
            conversation_id, reply = await ask(
                db,
                guest_session_id=session.id,
                conversation=conversation,
                question=payload.question.strip(),
                embedder=embedder,
                provider=bind_usage(provider, guest_session_id=usage_id, purpose=CHAT),
                rag=_rag_settings(settings),
                cache=cache,
            )
    except BaseException as exc:
        credit.settle(None)
        if isinstance(exc, GuestSessionEndedError):  # claimed since get_guest_session
            raise guest_session_invalid() from exc
        if isinstance(exc, GuestSessionBusyError):
            raise guest_session_busy() from exc
        raise
    return ChatResponse(
        conversation_id=conversation_id,
        reply=reply,
        credits_remaining=credit.settle(reply.kind, conversation_id),
        **degraded_fields(degraded.used),
    )


async def _with_first(first: dict, rest: AsyncGenerator[dict]) -> AsyncIterator[dict]:
    try:
        yield first
        async for event in rest:
            yield event
    finally:  # the client left: stop the answer now, as the response expects
        await rest.aclose()


@router.post("/chat/stream")
async def ask_legal_assistant_stream_as_guest(
    payload: ChatRequest,
    db: Session = Depends(get_db),
    session: GuestSession = Depends(require_guest_notice),
    settings: Settings = Depends(get_settings),
    provider: BaseLLMProvider = Depends(get_chat_provider),
    embedder: QueryEmbedder = Depends(get_chat_embedder),
    cache: AnswerCache | None = Depends(get_answer_cache),
    credit: QuestionCharge = Depends(get_guest_question_charge),
):
    """Same as ``POST /client/chat/stream``, for a guest who accepted the notice."""
    conversation = _chat_conversation(db, session, payload)
    usage_id = str(session.id)
    try:
        check_budget(guest_session_id=usage_id, purpose=CHAT)
    except BudgetExceededError as exc:
        return chat_stream_error(exc)
    # Before the stream starts, so a refusal is plain JSON with its status.
    remaining = credit.charge(conversation.id if conversation else None)
    bound = bind_usage(provider, guest_session_id=usage_id, purpose=CHAT)
    events = ask_stream(
        db,
        guest_session_id=session.id,
        conversation=conversation,
        question=payload.question.strip(),
        embedder=embedder,
        provider=bound,
        rag=_rag_settings(settings),
        cache=cache,
        on_left=credit.settle,
    )
    # The question is saved before the first event. Wait for that here, while the
    # response can still be a 401: once streaming starts the status is 200.
    try:
        first = await anext(events)
    except BaseException as exc:
        credit.settle(None)  # no response yet, so nothing else gives it back
        if isinstance(exc, GuestSessionEndedError):  # claimed since get_guest_session
            raise guest_session_invalid() from exc
        if isinstance(exc, GuestSessionBusyError):
            raise guest_session_busy() from exc
        if not isinstance(exc, Exception):  # cancelled
            raise
        logger.exception("Guest chat stream failed (%s)", type(exc).__name__)
        if not isinstance(exc, LLMError):  # as in chat_stream_response
            report_error(exc)
        return chat_stream_error(exc)
    return chat_stream_response(_with_first(first, events), bound, credit, remaining)


@router.get("/conversations", response_model=list[GuestConversationResponse])
def list_guest_conversations(
    db: Session = Depends(get_db),
    session: GuestSession = Depends(get_guest_session),
) -> list[GuestConversationResponse]:
    """This session's conversations, newest first."""
    records = db.scalars(
        select(Conversation)
        .where(Conversation.guest_session_id == session.id)
        .order_by(Conversation.created_at.desc())
    ).all()
    return [GuestConversationResponse.model_validate(c) for c in records]


@router.get(
    "/conversations/{conversation_id}", response_model=GuestConversationResponse
)
def get_guest_conversation(
    conversation_id: uuid.UUID,
    db: Session = Depends(get_db),
    session: GuestSession = Depends(get_guest_session),
) -> GuestConversationResponse:
    """One of this session's conversations; 404 for any other."""
    return GuestConversationResponse.model_validate(
        _own_conversation(db, session, conversation_id)
    )
