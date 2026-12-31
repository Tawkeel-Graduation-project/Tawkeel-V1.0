"""FastAPI router for client endpoints with strict RBAC and ownership isolation."""

import json
import logging
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from functools import lru_cache

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import StreamingResponse
from services.accounts.live import AccountDeletedError
from services.availability.service import weekly_slots_by_lawyer
from services.availability.slots import WeeklySlot
from services.guest.sessions import GuestSessionBusyError, GuestSessionEndedError
from services.intake.service import IntakeTurnError, close_if_abandoned, take_turn
from services.intake.summary import (
    SummaryConflictError,
    SummaryNotApprovedError,
    SummaryValidationError,
    approve_summary,
    update_summary,
)
from services.legal.registry import StaleVersionError
from services.llm.exceptions import BudgetExceededError, LLMError
from services.llm.factory import get_llm_provider
from services.llm.fallback import degraded_fields, primary_skipped, track_degraded
from services.llm.provider import BaseLLMProvider
from services.llm.usage import CHAT, INTAKE, bind_usage, check_budget
from services.matching.explanation import explain
from services.matching.rules import NOTES_AR, RANKING_RULE_AR
from services.matching.service import match_intake
from services.meetings.service import meetings_by_request
from services.rag.answer_cache import AnswerCache
from services.rag.chat import (
    QA_CONVERSATION,
    RagSettings,
    ask,
    ask_stream,
    stream_error_event,
)
from services.rag.embedder import build_embedder
from services.rag.presenter import ReplyKind
from services.rag.retrieval import QueryEmbedder
from services.requests.send import (
    UNKNOWN_LAWYER,
    LawyerUnavailableError,
    SendConflictError,
    SendLimitError,
    intake_requests,
    lawyer_cards,
    list_verified_lawyers,
    send_request,
)
from services.requests.service import transition_request
from services.requests.states import InvalidRequestTransitionError, RequestStatus
from services.workflows.intake import (
    IntakeContextError,
    IntakePhase,
    SubmittedMessage,
    find_active_intake,
    start_intake,
)
from services.workflows.service import WorkflowNotFoundError
from services.workflows.states import WorkflowKind
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.ai_rate_limit import enforce_ai_rate_limit
from app.auth.dependencies import require_client
from app.auth.ownership import (
    verify_case_ownership,
    verify_conversation_ownership,
    verify_request_ownership,
)
from app.availability.schemas import WeeklySlotBody
from app.client.schemas import (
    ApproveSummaryRequest,
    ChatRequest,
    ChatResponse,
    ClientCaseResponse,
    ClientConversationResponse,
    ClientLawyerResponse,
    ClientRequestResponse,
    IntakeResponse,
    IntakeTurnRequest,
    LawyerMatchesResponse,
    MatchedLawyerResponse,
    MatchNoteResponse,
    SendRequestBody,
    SentRequestResponse,
    StartIntakeRequest,
    UpdateSummaryRequest,
)
from app.core.config import Settings, get_settings
from app.core.error_tracking import report_error
from app.credits.charging import QuestionCharge, get_question_charge
from app.db.models import Case, Conversation, Request, User, Workflow
from app.db.session import get_db
from app.meetings.schemas import MeetingResponse

router = APIRouter(dependencies=[Depends(require_client)])
logger = logging.getLogger(__name__)

SEND_LIMIT_MESSAGES_AR = {
    SendLimitError.PER_LAWYER: (
        "وصلت إلى الحد الأقصى للطلبات المرسلة إلى هذا المحامي خلال 24 ساعة. "
        "يمكنك اختيار محامٍ آخر أو المحاولة لاحقاً."
    ),
    SendLimitError.PER_CLIENT: (
        "وصلت إلى الحد الأقصى للطلبات التي يمكنك إرسالها خلال 24 ساعة. "
        "يمكنك المحاولة لاحقاً."
    ),
}


@router.get("/requests", response_model=list[ClientRequestResponse])
def list_client_requests(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
) -> list[ClientRequestResponse]:
    """Retrieve all requests submitted by the authenticated client."""
    stmt = (
        select(Request)
        .where(Request.client_id == current_user.id)
        .order_by(Request.created_at.desc())
    )
    return _with_lawyer_cards(db, db.scalars(stmt).all())


def _with_lawyer_cards(
    db: Session, records: Sequence[Request]
) -> list[ClientRequestResponse]:
    """Each request with its lawyer's current name and badge (SCRUM-550), and
    its meeting (SCRUM-381)."""
    cards = lawyer_cards(db, {r.lawyer_id for r in records})
    meetings = {
        request_id: MeetingResponse.model_validate(m)
        for request_id, m in meetings_by_request(db, [r.id for r in records]).items()
    }
    return [
        ClientRequestResponse.model_validate(r).model_copy(
            update={
                "meeting": meetings.get(r.id),
                "lawyer_name": cards.get(r.lawyer_id, UNKNOWN_LAWYER).name,
                "lawyer_verified": cards.get(r.lawyer_id, UNKNOWN_LAWYER).verified,
            }
        )
        for r in records
    ]


def _cases(db: Session, records: Sequence[Case]) -> list[ClientCaseResponse]:
    """Each case with its lawyer's current name and badge (SCRUM-550)."""
    cards = lawyer_cards(db, {c.lawyer_id for c in records})
    return [
        ClientCaseResponse.model_validate(c).model_copy(
            update={
                "lawyer_name": cards.get(c.lawyer_id, UNKNOWN_LAWYER).name,
                "lawyer_verified": cards.get(c.lawyer_id, UNKNOWN_LAWYER).verified,
            }
        )
        for c in records
    ]


@router.get("/requests/{request_id}", response_model=ClientRequestResponse)
def get_client_request(
    request_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
) -> ClientRequestResponse:
    """Retrieve a single request owned by the authenticated client."""
    req = verify_request_ownership(db, request_id, current_user)
    return _with_lawyer_cards(db, [req])[0]


@router.post("/requests/{request_id}/cancel", response_model=ClientRequestResponse)
def cancel_client_request(
    request_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
) -> ClientRequestResponse:
    """Cancel a request the lawyer has not answered yet (SCRUM-575).

    409 unless it is still sent. The lawyer is notified and can no longer read
    the summary; the client may then send the same summary to another lawyer.
    """
    req = verify_request_ownership(db, request_id, current_user)
    try:
        transition_request(db, req, RequestStatus.CANCELLED, current_user.id)
    except InvalidRequestTransitionError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This request is already {exc.current}",
        ) from exc
    db.commit()
    return _with_lawyer_cards(db, [req])[0]


@router.get("/lawyers", response_model=list[ClientLawyerResponse])
def list_client_lawyers(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
) -> list[ClientLawyerResponse]:
    """Verified lawyers the client can send a request to (SCRUM-344), with
    their weekly slots (SCRUM-378; Africa/Cairo local times, no blocks)."""
    lawyers = list_verified_lawyers(db, current_user.id)
    slots = weekly_slots_by_lawyer(db, [profile.id for profile, _ in lawyers])
    return [
        ClientLawyerResponse(
            id=profile.id,
            full_name=user.full_name,
            niches=profile.niches or [],
            city=profile.city,
            fee_min=profile.fee_min,
            fee_max=profile.fee_max,
            years_experience=profile.years_experience,
            bio=profile.bio,
            verified=profile.verified,
            availability=[WeeklySlotBody.of(s) for s in slots.get(profile.id, [])],
        )
        for profile, user in lawyers
    ]


@router.get("/cases", response_model=list[ClientCaseResponse])
def list_client_cases(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
) -> list[ClientCaseResponse]:
    """Retrieve all cases originating from the authenticated client's requests."""
    stmt = (
        select(Case)
        .join(Request, Case.request_id == Request.id)
        .where(Request.client_id == current_user.id)
        .order_by(Case.created_at.desc())
    )
    return _cases(db, db.scalars(stmt).all())


@router.get("/cases/{case_id}", response_model=ClientCaseResponse)
def get_client_case(
    case_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
) -> ClientCaseResponse:
    """Retrieve a case belonging to the authenticated client."""
    case_obj = verify_case_ownership(db, case_id, current_user)
    return _cases(db, [case_obj])[0]


@router.get("/conversations", response_model=list[ClientConversationResponse])
def list_client_conversations(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
) -> list[ClientConversationResponse]:
    """Retrieve all conversations initiated by the authenticated client."""
    stmt = (
        select(Conversation)
        .where(Conversation.user_id == current_user.id)
        .order_by(Conversation.created_at.desc())
    )
    records = db.scalars(stmt).all()
    return [ClientConversationResponse.model_validate(c) for c in records]


@router.get(
    "/conversations/{conversation_id}",
    response_model=ClientConversationResponse,
)
def get_client_conversation(
    conversation_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
) -> ClientConversationResponse:
    """Retrieve a conversation owned by the authenticated client."""
    conv = verify_conversation_ownership(db, conversation_id, current_user)
    return ClientConversationResponse.model_validate(conv)


@router.post(
    "/intakes",
    response_model=IntakeResponse,
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "An intake is already active for this chat"}},
    dependencies=[Depends(enforce_ai_rate_limit)],
)
def start_client_intake(
    payload: StartIntakeRequest,
    response: Response,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
    settings: Settings = Depends(get_settings),
) -> IntakeResponse:
    """'Request a Lawyer': start the intake workflow from a chat (SCRUM-331).

    The chat is snapshotted into the workflow, which moves to ``running`` with
    phase ``INTAKE``. Returns 201 when started, or 200 with the existing run if
    this conversation already has an active intake.
    """
    conversation = None
    submitted = None
    if payload.conversation_id is not None:
        conversation = verify_conversation_ownership(
            db, payload.conversation_id, current_user
        )
        if conversation.type != "qa":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Only a legal Q&A conversation can start a lawyer request",
            )
        # An abandoned intake is closed first (SCRUM-337): with facts it is
        # returned in summary review, otherwise a fresh intake is started.
        existing = find_active_intake(db, conversation.id)
        if existing is not None:
            close_if_abandoned(
                db,
                existing,
                actor_id=current_user.id,
                after=_abandon_after(settings),
            )
    else:
        submitted = [
            SubmittedMessage(
                role=m.role,
                content=m.content,
                citations=[
                    c.model_dump(by_alias=True, exclude_none=True) for c in m.citations
                ],
            )
            for m in payload.messages or []
        ]

    try:
        result = start_intake(
            db,
            client_id=current_user.id,
            conversation=conversation,
            submitted_messages=submitted,
        )
    except IntakeContextError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc

    if not result.created:
        response.status_code = status.HTTP_200_OK
    return _intake_response(db, result.workflow)


def _intake_response(db: Session, wf: Workflow) -> IntakeResponse:
    # Requests exist only after approval, so skip the query before that.
    approved = (wf.state or {}).get("phase") == IntakePhase.APPROVED
    requests = intake_requests(db, wf.id) if approved else []
    return IntakeResponse.from_workflow(
        wf, requests, lawyer_cards(db, {r.lawyer_id for r in requests})
    )


def _abandon_after(settings: Settings) -> timedelta:
    return timedelta(hours=settings.intake_abandon_after_hours)


def _owned_intake(db: Session, intake_id: uuid.UUID, current_user: User) -> Workflow:
    """Load an intake run the client owns (404 if missing, 403 if not theirs)."""
    wf = db.scalar(
        select(Workflow).where(
            Workflow.id == intake_id,
            Workflow.kind == WorkflowKind.INTAKE.value,
        )
    )
    if wf is None or wf.conversation_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Intake not found"
        )
    # Ownership follows the conversation the intake started from.
    verify_conversation_ownership(db, wf.conversation_id, current_user)
    return wf


@router.get("/intakes/{intake_id}", response_model=IntakeResponse)
def get_client_intake(
    intake_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
    settings: Settings = Depends(get_settings),
) -> IntakeResponse:
    """Retrieve an intake workflow started by the authenticated client.

    An intake left unanswered for ``intake_abandon_after_hours`` is closed
    here first (SCRUM-337), so the client sees its current state.
    """
    wf = _owned_intake(db, intake_id, current_user)
    wf = close_if_abandoned(
        db, wf, actor_id=current_user.id, after=_abandon_after(settings)
    )
    return _intake_response(db, wf)


def get_chat_provider(settings: Settings = Depends(get_settings)) -> BaseLLMProvider:
    """LLM provider for the legal assistant chat (overridable in tests)."""
    return get_llm_provider(settings)


def get_chat_embedder(settings: Settings = Depends(get_settings)) -> QueryEmbedder:
    """Embedding model for the legal assistant chat (overridable in tests)."""
    return build_embedder(settings)


def _chat_conversation(
    db: Session, payload: ChatRequest, current_user: User
) -> Conversation | None:
    """The client's qa conversation to continue, or None to start one."""
    if payload.conversation_id is None:
        return None
    conversation = verify_conversation_ownership(
        db, payload.conversation_id, current_user
    )
    if conversation.type != QA_CONVERSATION:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Only a legal Q&A conversation can be continued here",
        )
    return conversation


def _rag_settings(settings: Settings) -> RagSettings:
    return RagSettings.for_chat(settings)


@lru_cache(maxsize=4)
def _answer_cache(path: str, similarity: float) -> AnswerCache:
    return AnswerCache(path or None, similarity=similarity)


def get_answer_cache(settings: Settings = Depends(get_settings)) -> AnswerCache | None:
    """Saved answers for repeated questions; one per process (overridable in tests)."""
    if not settings.rag_answer_cache:
        return None
    return _answer_cache(
        settings.rag_answer_cache_path, settings.rag_answer_cache_similarity
    )


@router.post("/chat/stream", dependencies=[Depends(enforce_ai_rate_limit)])
async def ask_legal_assistant_stream(
    payload: ChatRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
    settings: Settings = Depends(get_settings),
    provider: BaseLLMProvider = Depends(get_chat_provider),
    embedder: QueryEmbedder = Depends(get_chat_embedder),
    cache: AnswerCache | None = Depends(get_answer_cache),
    credit: QuestionCharge = Depends(get_question_charge),
) -> StreamingResponse:
    """Ask the legal assistant, with progress (SCRUM-462).

    Newline-delimited JSON, one event per line: ``started`` (with the
    conversation id), one ``claim`` per sentence as soon as it is written
    and checked, then ``reply`` (same reply as ``POST /client/chat``, with the
    citations). Same
    checks and errors as ``POST /client/chat``, raised before streaming.
    A failure after streaming started ends the stream with one ``error``
    event (``services.rag.chat.stream_error_event``) instead of cutting it.

    Credits (SCRUM-542): charged before streaming (402 ``credits_exhausted``
    / 409 ``duplicate_request`` as JSON, never mid-stream); ``started`` and
    ``reply`` carry ``credits_remaining``. No answer (an ``error`` event, a
    failure reply, a disconnect before any ``claim``, or before the body
    starts): the credit is given back. After a disconnect once a ``claim`` was
    sent the answer is still finished and saved in the conversation, and the
    credit is kept (given back if that answer failed).
    """
    conversation = _chat_conversation(db, payload, current_user)
    try:  # SCRUM-484: before the question is saved
        check_budget(user_id=current_user.id, purpose=CHAT)
    except BudgetExceededError as exc:
        return chat_stream_error(exc)
    remaining = credit.charge(conversation.id if conversation else None)
    bound = bind_usage(provider, user_id=current_user.id, purpose=CHAT)
    events = ask_stream(
        db,
        user_id=current_user.id,
        conversation=conversation,
        question=payload.question.strip(),
        embedder=embedder,
        provider=bound,
        rag=_rag_settings(settings),
        cache=cache,
        on_left=credit.settle,
    )
    return await start_chat_stream(events, bound, credit, remaining)


# The asker is gone: refused with a status by the caller or ``app.main``.
_ASKER_GONE = (AccountDeletedError, GuestSessionEndedError, GuestSessionBusyError)


async def start_chat_stream(
    events: AsyncGenerator[dict],
    provider: BaseLLMProvider,
    credit: QuestionCharge,
    remaining: int | None,
) -> StreamingResponse:
    """``chat_stream_response`` once the question is saved, which is before the
    first event: until then the answer can still be a 401, but once streaming
    starts the status is 200. Shared with the guest chat."""
    try:
        first = await anext(events)
    except BaseException as exc:
        credit.settle(None)  # no response yet, so nothing else gives it back
        if isinstance(exc, _ASKER_GONE) or not isinstance(exc, Exception):
            raise  # the second: cancelled
        logger.exception("Chat stream failed (%s)", type(exc).__name__)
        if not isinstance(exc, LLMError):  # as in chat_stream_response
            report_error(exc)
        return chat_stream_error(exc)
    return chat_stream_response(_with_first(first, events), provider, credit, remaining)


async def _with_first(first: dict, rest: AsyncGenerator[dict]) -> AsyncIterator[dict]:
    try:
        yield first
        async for event in rest:
            yield event
    finally:  # the client left: stop the answer now, as the response expects
        await rest.aclose()


def chat_stream_response(
    events,
    provider: BaseLLMProvider,
    credit: QuestionCharge | None = None,
    remaining: int | None = None,
) -> StreamingResponse:
    """NDJSON response for ``ask_stream`` events; shared with the guest chat
    (SCRUM-538). A failure after streaming started becomes one ``error``
    event instead of a cut stream. ``credit`` is the question's charge with
    its ``remaining`` balance; without one nothing is
    settled and ``credits_remaining`` is null."""
    if credit is None:
        credit = QuestionCharge(None, None, "")  # unlimited: settles nothing
    state = {"conversation_id": None, "delivered": False}

    def close() -> None:
        """Settle what the stream left open: keep the credit once a claim was
        sent, else give it back. A no-op once settled, as ``ask_stream`` does
        itself when the client leaves (``on_left``)."""
        kind = ReplyKind.ANSWERED if state["delivered"] else None
        credit.settle(kind, state["conversation_id"])

    async def lines():
        try:
            with track_degraded() as degraded:  # SCRUM-487
                async for event in events:
                    if event["type"] == "claim":
                        # Set before the yield: once it is handed over, a
                        # disconnect must not give the credit back.
                        state["delivered"] = True
                    elif event["type"] == "started":
                        conversation_id = uuid.UUID(event["conversation_id"])
                        state["conversation_id"] = conversation_id
                        # Known up front only when OpenAI is being skipped.
                        event = {
                            **event,
                            "credits_remaining": remaining,
                            **degraded_fields(primary_skipped(provider)),
                        }
                    elif event["type"] == "reply":
                        left = credit.settle(
                            event["reply"]["kind"], state["conversation_id"]
                        )
                        event = {
                            **event,
                            "credits_remaining": left,
                            **degraded_fields(degraded.used),
                        }
                    yield json.dumps(event, ensure_ascii=False) + "\n"
        except Exception as exc:  # the response has started: no HTTP error now
            logger.exception("Chat stream failed (%s)", type(exc).__name__)
            if not isinstance(exc, LLMError):  # those are expected (SCRUM-601)
                report_error(exc)
            credit.settle(None, state["conversation_id"])
            yield json.dumps(stream_error_event(exc), ensure_ascii=False) + "\n"
        finally:  # the client went away before the reply
            # Stop the answer first: it may still be using the session that
            # settling commits on.
            await events.aclose()
            close()

    # The response settles too: if the client leaves before the body starts,
    # ``lines()`` never runs, and after a disconnect its ``finally`` may run
    # later than the response ends.
    return _ndjson(lines(), on_close=close)


def chat_stream_error(exc: Exception) -> StreamingResponse:
    """A one-event stream for an error found before streaming (budget)."""
    return _ndjson(_single_event(stream_error_event(exc)))


async def _single_event(event: dict):
    yield json.dumps(event, ensure_ascii=False) + "\n"


class _SettlingStream(StreamingResponse):
    """A stream that runs ``on_close`` once the response is over, however it
    ended (finished, failed, or the client left before the body started)."""

    def __init__(self, content, *, on_close, **kwargs) -> None:
        super().__init__(content, **kwargs)
        self._on_close = on_close

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A disconnect at ``send`` leaves the body suspended, its work
            # still running on the session: close it before settling.
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                await aclose()
            self._on_close()


def _ndjson(lines, on_close=None) -> StreamingResponse:
    kwargs = {
        "media_type": "application/x-ndjson",
        "headers": {"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    }
    if on_close is None:
        return StreamingResponse(lines, **kwargs)
    return _SettlingStream(lines, on_close=on_close, **kwargs)


@router.post(
    "/chat",
    response_model=ChatResponse,
    dependencies=[Depends(enforce_ai_rate_limit)],
)
async def ask_legal_assistant(
    payload: ChatRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
    settings: Settings = Depends(get_settings),
    provider: BaseLLMProvider = Depends(get_chat_provider),
    embedder: QueryEmbedder = Depends(get_chat_embedder),
    cache: AnswerCache | None = Depends(get_answer_cache),
    credit: QuestionCharge = Depends(get_question_charge),
) -> ChatResponse:
    """Ask the legal assistant a question (SCRUM-461).

    The answer comes only from retrieved legal sources, with citations, or is
    a clear "no reliable source" / "temporarily unavailable" reply. Question
    and reply are saved in the client's ``qa`` conversation (a new one when
    ``conversation_id`` is omitted), which "Request a Lawyer" then uses.
    403/404 for a conversation that isn't the client's; 422 if it is not a
    legal Q&A conversation.

    Credits (SCRUM-542): one per question, charged before the model (402
    ``credits_exhausted``, 409 ``duplicate_request`` for a replayed
    ``Idempotency-Key``) and given back if the question got no answer.
    """
    conversation = _chat_conversation(db, payload, current_user)
    # SCRUM-484: 503 budget_exceeded / 429 user_limit_reached (app.main
    # handler) before the question is saved.
    check_budget(user_id=current_user.id, purpose=CHAT)
    credit.charge(conversation.id if conversation else None)
    try:
        with track_degraded() as degraded:  # SCRUM-487
            conversation_id, reply = await ask(
                db,
                user_id=current_user.id,
                conversation=conversation,
                question=payload.question.strip(),
                embedder=embedder,
                provider=bind_usage(provider, user_id=current_user.id, purpose=CHAT),
                rag=_rag_settings(settings),
                cache=cache,
            )
    except BaseException:
        credit.settle(None)
        raise
    return ChatResponse(
        conversation_id=conversation_id,
        reply=reply,
        # A degraded answer is a real answer: charged like any other.
        credits_remaining=credit.settle(reply.kind, conversation_id),
        **degraded_fields(degraded.used),
    )


def get_intake_provider(settings: Settings = Depends(get_settings)) -> BaseLLMProvider:
    """LLM provider for the intake agent (overridable in tests)."""
    return get_llm_provider(settings)


@router.post(
    "/intakes/{intake_id}/turns",
    response_model=IntakeResponse,
    dependencies=[Depends(enforce_ai_rate_limit)],
)
async def take_client_intake_turn(
    intake_id: uuid.UUID,
    payload: IntakeTurnRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
    provider: BaseLLMProvider = Depends(get_intake_provider),
    settings: Settings = Depends(get_settings),
) -> IntakeResponse:
    """Talk to the intake agent (SCRUM-248).

    ``content: null`` opens the intake: the agent pre-fills fields from the
    client's chat messages and asks its first question. Afterwards each call
    sends the client's answer and returns the agent's next question, or
    ``complete: true`` once intake ends: everything is collected or declined,
    the client says they have nothing more to add (e.g. "ليس لدي ما أضيفه"),
    or the question cap is reached. ``exit_reason`` says which (SCRUM-336).
    An answer to an intake idle past ``intake_abandon_after_hours`` is refused
    with 409 after the intake is closed as abandoned (SCRUM-337).
    """
    wf = _owned_intake(db, intake_id, current_user)
    wf = close_if_abandoned(
        db, wf, actor_id=current_user.id, after=_abandon_after(settings)
    )
    if (wf.state or {}).get("intake", {}).get("exit_reason") == "abandoned":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Intake was closed after inactivity",
        )
    # SCRUM-484: refused before the turn starts, so the intake is unchanged
    # (503 budget_exceeded / 429 user_limit_reached, app.main handler).
    check_budget(user_id=current_user.id, purpose=INTAKE)
    try:
        with track_degraded() as degraded:  # SCRUM-487, the case summary too
            run, _ = await take_turn(
                db,
                bind_usage(provider, user_id=current_user.id, purpose=INTAKE),
                intake_id,
                actor_id=current_user.id,
                client_message=payload.content,
                max_questions=settings.intake_max_questions,
            )
    except IntakeTurnError as exc:  # includes IntakeConflictError
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    return _intake_response(db, run).model_copy(update=degraded_fields(degraded.used))


def _summary_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, SummaryValidationError):
        code = status.HTTP_422_UNPROCESSABLE_CONTENT
    else:
        code = status.HTTP_409_CONFLICT
    return HTTPException(status_code=code, detail=str(exc))


def _preferred_times(
    payload: UpdateSummaryRequest | ApproveSummaryRequest,
) -> list[WeeklySlot] | None:
    """None when the key was left out; null and [] both mean "none"."""
    if "preferred_times_structured" not in payload.model_fields_set:
        return None
    return [s.to_slot() for s in payload.preferred_times_structured or []]


@router.patch("/intakes/{intake_id}/summary", response_model=IntakeResponse)
def update_client_intake_summary(
    intake_id: uuid.UUID,
    payload: UpdateSummaryRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
) -> IntakeResponse:
    """Edit the intake summary while it is under review (SCRUM-342).

    ``null`` or ``""`` marks a field "not provided". 409 before the intake is
    complete or after approval; 422 for an unknown field or invalid value.
    """
    _owned_intake(db, intake_id, current_user)
    try:
        run = update_summary(
            db,
            intake_id,
            payload.fields,
            actor_id=current_user.id,
            preferred_times=_preferred_times(payload),
        )
    except (SummaryConflictError, SummaryValidationError) as exc:
        raise _summary_http_error(exc) from exc
    db.commit()
    db.refresh(run)
    return _intake_response(db, run)


def _stale(exc: StaleVersionError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"code": "stale_version", "versions": exc.versions},
    )


@router.post("/intakes/{intake_id}/approve", response_model=IntakeResponse)
def approve_client_intake_summary(
    intake_id: uuid.UUID,
    payload: ApproveSummaryRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
) -> IntakeResponse:
    """Approve the summary exactly as stored; nothing reaches a lawyer before this.

    409 if not under review, already approved, a required field is missing, or
    ``fields`` differs from the stored summary. Records consent and audit.
    """
    _owned_intake(db, intake_id, current_user)
    try:
        run = approve_summary(
            db,
            intake_id,
            payload.fields,
            actor_id=current_user.id,
            share_summary_version=payload.share_summary_version,
            preferred_times=_preferred_times(payload) or [],
        )
    except StaleVersionError as exc:
        raise _stale(exc) from exc
    except (SummaryConflictError, SummaryValidationError) as exc:
        raise _summary_http_error(exc) from exc
    db.commit()
    db.refresh(run)
    return _intake_response(db, run)


@router.get("/intakes/{intake_id}/lawyers", response_model=LawyerMatchesResponse)
def match_client_intake_lawyers(
    intake_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
) -> LawyerMatchesResponse:
    """Verified lawyers for this intake, filtered and ranked by fixed rules
    (SCRUM-352): niche, then budget; rating, then the next free slot. Read from
    the approved summary only (409 before approval). Lawyers who declined this
    intake or let it expire are left out. No paid placement. Each lawyer has a
    fixed Arabic "why suggested" line from profile data only (SCRUM-353)."""
    run = _owned_intake(db, intake_id, current_user)
    try:
        found = match_intake(db, run, client_id=current_user.id, now=datetime.now(UTC))
    except SummaryNotApprovedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The summary has not been approved",
        ) from exc
    lawyers = []
    for match in found.result.matches:
        profile, user = found.profiles[match.candidate.id]
        lawyers.append(
            MatchedLawyerResponse(
                id=profile.id,
                full_name=user.full_name,
                niches=profile.niches or [],
                city=profile.city,
                fee_min=profile.fee_min,
                fee_max=profile.fee_max,
                years_experience=profile.years_experience,
                bio=profile.bio,
                verified=profile.verified,
                availability=[WeeklySlotBody.of(s) for s in match.candidate.slots],
                rating=match.candidate.rating,
                within_budget=match.within_budget,
                nearest=match.nearest,
                explanation=explain(match, niche=found.criteria.niche),
            )
        )
    return LawyerMatchesResponse(
        ranking_rule=RANKING_RULE_AR,
        notes=[
            MatchNoteResponse(code=code, message_ar=NOTES_AR[code])
            for code in found.result.notes
        ],
        lawyers=lawyers,
    )


@router.post(
    "/intakes/{intake_id}/send",
    response_model=SentRequestResponse,
    status_code=status.HTTP_201_CREATED,
)
def send_client_intake(
    intake_id: uuid.UUID,
    payload: SendRequestBody,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_client),
) -> SentRequestResponse:
    """Send the approved summary to a verified lawyer (SCRUM-344).

    The server copies the approved snapshot; the browser never sends it. 409 if
    not approved, a request is still sent/accepted, or this lawyer already
    declined this intake; 404 for an unknown or unverified lawyer. After a
    decline, expiry or cancel a new request is created and the old one kept.
    429 (``lawyer_request_limit`` or ``client_request_limit``) after too many
    requests in 24 hours, counting cancelled and closed ones (SCRUM-575).
    """
    _owned_intake(db, intake_id, current_user)
    try:
        req = send_request(
            db,
            intake_id,
            payload.lawyer_id,
            actor_id=current_user.id,
            share_summary_version=payload.share_summary_version,
        )
    except StaleVersionError as exc:
        raise _stale(exc) from exc
    except WorkflowNotFoundError as exc:  # its client just deleted their data
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Intake not found"
        ) from exc
    except SendLimitError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": exc.code,
                "message_ar": SEND_LIMIT_MESSAGES_AR[exc.code],
                "retryable": False,
                # Also here: a browser on another origin can't read the header.
                "retry_after_seconds": exc.retry_after_seconds,
            },
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except LawyerUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except SendConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    db.commit()
    return SentRequestResponse.model_validate(req)
