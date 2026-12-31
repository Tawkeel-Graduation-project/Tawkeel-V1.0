"""Pydantic schemas for client portal endpoints."""

import uuid
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator
from services.availability.slots import MAX_SLOTS
from services.intake.agent import new_intake_state
from services.intake.fields import ALL_FIELDS
from services.intake.summary import PREFERRED_TIMES_KEY
from services.rag.chain import MAX_QUESTION_CHARS as CHAT_MAX_QUESTION_CHARS
from services.rag.presenter import AssistantReply
from services.requests.send import UNKNOWN_LAWYER, LawyerCard
from services.requests.states import RequestStatus

from app.availability.schemas import WeeklySlotBody
from app.core.timestamps import UTCDateTime

# A row not yet flushed has None (the column default is applied on insert).
SystemFlag = Annotated[bool, BeforeValidator(bool)]


class ClientRequestResponse(BaseModel):
    """Client representation of a service request."""

    id: uuid.UUID
    lawyer_id: uuid.UUID
    niche: str | None
    summary: dict[str, Any] | None
    status: RequestStatus
    client_confirmed_at: UTCDateTime | None
    created_at: UTCDateTime
    # SCRUM-344: which intake it was sent from, and the lawyer's answer.
    intake_id: uuid.UUID | None
    lawyer_name: str | None = None
    # SCRUM-550: the lawyer's badge now (not when the request was sent). A
    # deleted lawyer: no name, false.
    lawyer_verified: bool = False
    responded_at: UTCDateTime | None
    decline_reason: str | None
    # SCRUM-550: declined by the platform because the lawyer is no longer
    # available, not by the lawyer ("no longer available", not "declined").
    declined_by_system: SystemFlag = False

    model_config = ConfigDict(from_attributes=True)


# --- Send to a lawyer (SCRUM-344) --------------------------------------------


class LawyerSummaryResponse(BaseModel):
    """A verified lawyer the client can send a request to."""

    id: uuid.UUID  # lawyer_profiles.id
    full_name: str | None
    niches: list[str]
    city: str | None
    fee_min: int | None
    fee_max: int | None
    years_experience: int | None
    bio: str | None
    # SCRUM-551: drives the card's verified badge. Always true today (only
    # verified lawyers are listed), but the screen reads it, never assumes it.
    verified: bool


class ClientLawyerResponse(LawyerSummaryResponse):
    """``GET /client/lawyers``: plus the lawyer's weekly slots (SCRUM-378), for
    matching and scheduling later. Never time-off blocks or their reasons."""

    availability: list[WeeklySlotBody]


class MatchNoteResponse(BaseModel):
    """Why the list is wider or shorter than expected (SCRUM-352)."""

    code: Literal[
        "niche_unknown",
        "no_niche_match",
        "budget_unknown",
        "no_budget_fit",
        "no_fee_info",
    ]
    message_ar: str


class MatchedLawyerResponse(ClientLawyerResponse):
    """A matched lawyer (SCRUM-352). ``within_budget`` is None when the
    intake has no readable budget; ``nearest`` marks a lawyer shown only
    because nobody fit the budget. ``explanation``: why this lawyer was
    suggested, one Arabic line from profile data only (SCRUM-353)."""

    rating: float | None
    within_budget: bool | None
    nearest: bool
    explanation: str


class LawyerMatchesResponse(BaseModel):
    """``GET /client/intakes/{id}/lawyers``: ranked, no paid placement."""

    ranking_rule: str
    notes: list[MatchNoteResponse]
    lawyers: list[MatchedLawyerResponse]


class SendRequestBody(BaseModel):
    """Send the approved summary to a lawyer; the server supplies the summary."""

    lawyer_id: uuid.UUID
    # SCRUM-558: as in ApproveSummaryRequest; each send is its own consent.
    share_summary_version: str | None = Field(default=None, max_length=64)


class SentRequestResponse(BaseModel):
    id: uuid.UUID
    lawyer_id: uuid.UUID
    status: RequestStatus
    created_at: UTCDateTime

    model_config = ConfigDict(from_attributes=True)


class IntakeRequestResponse(BaseModel):
    """A request sent from an intake, as shown on the intake."""

    id: uuid.UUID
    lawyer_id: uuid.UUID
    status: RequestStatus
    created_at: UTCDateTime
    responded_at: UTCDateTime | None
    decline_reason: str | None
    declined_by_system: SystemFlag = False  # see ClientRequestResponse
    # SCRUM-550: the lawyer's current name and badge (deleted: null, false).
    lawyer_name: str | None = None
    lawyer_verified: bool = False

    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def of(cls, request: Any, card: LawyerCard) -> "IntakeRequestResponse":
        return cls.model_validate(request).model_copy(
            update={"lawyer_name": card.name, "lawyer_verified": card.verified}
        )


class ClientCaseResponse(BaseModel):
    """Client representation of an active or closed case."""

    id: uuid.UUID
    request_id: uuid.UUID
    # SCRUM-550: the case's lawyer, with their current name and badge.
    lawyer_id: uuid.UUID
    lawyer_name: str | None = None
    lawyer_verified: bool = False
    status: str
    summary: dict[str, Any] | None
    created_at: UTCDateTime
    updated_at: UTCDateTime

    model_config = ConfigDict(from_attributes=True)


class ClientConversationResponse(BaseModel):
    """Client representation of an intake or legal Q&A conversation."""

    id: uuid.UUID
    type: str
    case_id: uuid.UUID | None
    created_at: UTCDateTime

    model_config = ConfigDict(from_attributes=True)


# --- Lawyer-request intake (SCRUM-331) ---------------------------------------

MAX_INTAKE_MESSAGES = 100
MAX_MESSAGE_CHARS = 20_000
MAX_CITATIONS_PER_MESSAGE = 30


class IntakeCitation(BaseModel):
    """A citation as shown in the chat (mirrors the frontend ``Citation``)."""

    id: str = Field(max_length=200)
    source_type: str | None = Field(default=None, max_length=200, alias="sourceType")
    source_name: str | None = Field(default=None, max_length=500, alias="sourceName")
    article_number: str | None = Field(
        default=None, max_length=100, alias="articleNumber"
    )
    title: str | None = Field(default=None, max_length=500)
    text: str | None = Field(default=None, max_length=MAX_MESSAGE_CHARS)
    # The editor's notes on the article (repealed, amended, struck down).
    notes: list[Annotated[str, Field(max_length=MAX_MESSAGE_CHARS)]] | None = Field(
        default=None, max_length=20
    )
    url: str | None = Field(default=None, max_length=2000)

    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class IntakeChatMessage(BaseModel):
    """One chat message carried over into the intake."""

    role: Literal["user", "assistant"]
    content: str = Field(max_length=MAX_MESSAGE_CHARS)
    citations: list[IntakeCitation] = Field(
        default_factory=list, max_length=MAX_CITATIONS_PER_MESSAGE
    )


class StartIntakeRequest(BaseModel):
    """Start a lawyer request from a chat.

    Send ``conversation_id`` for a chat the server saved, or ``messages`` for a
    chat that only exists in the browser (stored as ``client_submitted``).
    """

    conversation_id: uuid.UUID | None = None
    messages: list[IntakeChatMessage] | None = Field(
        default=None, min_length=1, max_length=MAX_INTAKE_MESSAGES
    )

    @model_validator(mode="after")
    def _exactly_one_source(self) -> "StartIntakeRequest":
        if (self.conversation_id is None) == (self.messages is None):
            raise ValueError("Provide exactly one of conversation_id or messages")
        return self


class IntakeContextMessage(BaseModel):
    role: str
    content: str
    citations: list[dict[str, Any]]


class IntakeFieldValue(BaseModel):
    status: Literal["missing", "provided", "not_provided"]
    value: str | None


class IntakeTurn(BaseModel):
    role: Literal["agent", "client"]
    content: str
    field: str | None


class IntakeCitedArticle(BaseModel):
    source_name: str | None
    article_number: str | None
    title: str | None


class IntakeCaseSummary(BaseModel):
    """The generated summary around the fields (SCRUM-338)."""

    # "generated" (model pass) or "fallback" (turn-by-turn values only).
    source: str | None
    overview: str | None
    # Field -> the client's own words supporting its value.
    evidence: dict[str, list[str]]
    # Copied from the assistant's chat answers, never generated.
    cited_articles: list[IntakeCitedArticle]
    # Fields (and "overview") the client changed during review.
    client_edited: list[str]


class IntakeSummaryFlag(BaseModel):
    """A summary value that doesn't match what the client said (SCRUM-339)."""

    # unsupported_number | unsupported_month | no_source | mismatch
    issue: str
    # The number, month or key that didn't match, if any.
    detail: str | None


class IntakeResponse(BaseModel):
    """An intake workflow as the client sees it."""

    id: uuid.UUID
    kind: str
    status: str
    phase: str | None
    conversation_id: uuid.UUID | None
    context_source: str | None
    context_messages: list[IntakeContextMessage]
    # Intake agent progress (SCRUM-248); empty until the intake is opened.
    fields: dict[str, IntakeFieldValue]
    turns: list[IntakeTurn]
    complete: bool
    # Why intake ended (SCRUM-336): "fields_complete" | "client_finished" |
    # "max_questions"; None while intake is still running.
    exit_reason: str | None = None
    # SCRUM-338: set once intake ends; None while it is still running.
    case_summary: IntakeCaseSummary | None = None
    # SCRUM-378: the client's preferred times as weekly slots (Africa/Cairo
    # local times, weekday 0 = Monday); the free-text field stays in ``fields``.
    preferred_times_structured: list[WeeklySlotBody] = Field(default_factory=list)
    # SCRUM-339: field (or "overview") -> why it should be reviewed. Shown to
    # the client only; never part of what a lawyer receives.
    summary_flags: dict[str, list[IntakeSummaryFlag]] = Field(default_factory=dict)
    # When the client approved the summary (SCRUM-342); None until then.
    approved_at: UTCDateTime | None
    created_at: UTCDateTime
    # SCRUM-344: the latest request sent from this intake, and older ones
    # (oldest first).
    request: IntakeRequestResponse | None
    previous_requests: list[IntakeRequestResponse]
    # SCRUM-487: on POST .../turns only; see ChatResponse.
    degraded: bool = False
    notice_ar: str | None = None

    @classmethod
    def from_workflow(
        cls,
        wf: Any,
        requests: Sequence[Any] = (),
        cards: Mapping[uuid.UUID, LawyerCard] | None = None,
    ) -> "IntakeResponse":
        """``requests``: this intake's requests, oldest first; ``cards``: their
        lawyers' current names and badges (``lawyer_cards``)."""
        cards = cards or {}

        def item(r: Any) -> IntakeRequestResponse:
            return IntakeRequestResponse.of(r, cards.get(r.lawyer_id, UNKNOWN_LAWYER))

        state = wf.state or {}
        context = state.get("context") or {}
        intake = state.get("intake") or new_intake_state()
        return cls(
            id=wf.id,
            kind=wf.kind,
            status=wf.status,
            phase=state.get("phase"),
            conversation_id=wf.conversation_id,
            context_source=context.get("source"),
            context_messages=[
                IntakeContextMessage(
                    role=m.get("role", ""),
                    content=m.get("content", ""),
                    citations=m.get("citations") or [],
                )
                for m in context.get("messages", [])
            ],
            fields={
                k: IntakeFieldValue(status=v["status"], value=v.get("value"))
                for k, v in intake["fields"].items()
            },
            turns=[
                IntakeTurn(role=t["role"], content=t["content"], field=t.get("field"))
                for t in intake["turns"]
            ],
            complete=bool(intake.get("complete")),
            exit_reason=intake.get("exit_reason"),
            case_summary=_case_summary(intake),
            preferred_times_structured=[
                WeeklySlotBody(**slot) for slot in intake.get(PREFERRED_TIMES_KEY) or []
            ],
            summary_flags={
                key: [
                    IntakeSummaryFlag(issue=f["issue"], detail=f.get("detail"))
                    for f in flags
                ]
                for key, flags in (
                    (intake.get("validation") or {}).get("flags") or {}
                ).items()
            },
            approved_at=(state.get("summary") or {}).get("approved_at"),
            created_at=wf.created_at,
            request=item(requests[-1]) if requests else None,
            previous_requests=[item(r) for r in requests[:-1]],
        )


def _case_summary(intake: dict[str, Any]) -> IntakeCaseSummary | None:
    meta = intake.get("case_summary")
    if not meta:
        return None
    return IntakeCaseSummary(
        source=meta.get("source"),
        overview=meta.get("overview"),
        evidence=meta.get("evidence") or {},
        cited_articles=[
            IntakeCitedArticle(
                source_name=a.get("source_name"),
                article_number=a.get("article_number"),
                title=a.get("title"),
            )
            for a in meta.get("cited_articles") or []
        ],
        client_edited=meta.get("client_edited") or [],
    )


class ChatRequest(BaseModel):
    """A question for the legal assistant (SCRUM-461).

    Without ``conversation_id`` a new conversation is started.
    """

    question: str = Field(min_length=1, max_length=CHAT_MAX_QUESTION_CHARS)
    conversation_id: uuid.UUID | None = None


class ChatResponse(BaseModel):
    """The assistant's reply and the conversation it was saved in."""

    conversation_id: uuid.UUID
    reply: AssistantReply
    # Free questions left after this one (SCRUM-542); null when unlimited. A
    # question that got no answer is given back, and already counted here.
    credits_remaining: int | None = None
    # SCRUM-487: true when the local model answered because OpenAI couldn't;
    # notice_ar is then the line to show ("answers may be slower").
    degraded: bool = False
    notice_ar: str | None = None


class IntakeTurnRequest(BaseModel):
    """Answer the intake agent, or ``content: null`` to open the intake."""

    content: str | None = Field(default=None, min_length=1, max_length=4000)


# --- Summary review and approval (SCRUM-342) --------------------------------

# One value per field; null or "" means "not provided". Keys and values are
# checked by services.intake.summary (unknown field or invalid value -> 422).
SummaryFields = dict[str, str | None]
MAX_APPROVE_FIELDS = 100


class UpdateSummaryRequest(BaseModel):
    """Edit some summary fields (or ``overview``) while in SUMMARY_REVIEW."""

    fields: SummaryFields = Field(default_factory=dict, max_length=len(ALL_FIELDS) + 1)
    # SCRUM-378: replaces the stored structured preferred times; omitted leaves
    # them as they are, null or [] clears them. Same rules as lawyer slots.
    preferred_times_structured: list[WeeklySlotBody] | None = Field(
        default=None, max_length=MAX_SLOTS
    )


class ApproveSummaryRequest(BaseModel):
    """Approve the summary exactly as the client saw it (``fields``)."""

    confirmed: Literal[True]
    # Only compared with the stored summary: extra keys are a mismatch (409),
    # so the cap here just bounds the payload.
    fields: SummaryFields = Field(max_length=MAX_APPROVE_FIELDS)
    # SCRUM-558: the share_summary consent text shown (GET /legal/share_summary).
    # Omitted: the current one is recorded. Stale: 409 stale_version.
    share_summary_version: str | None = Field(default=None, max_length=64)
    # SCRUM-378: the structured preferred times the client saw; compared like
    # ``fields`` (omitted counts as none), 409 if they differ from the stored.
    preferred_times_structured: list[WeeklySlotBody] | None = Field(
        default=None, max_length=MAX_SLOTS
    )
