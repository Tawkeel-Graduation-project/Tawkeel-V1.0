import uuid
from datetime import date, datetime, time

from pgvector.sqlalchemy import Vector
from services.accounts.phone import PHONE_CHECK
from services.credits.types import REASON_CHECK as CREDIT_REASON_CHECK
from services.credits.types import SUBJECT_CHECK as CREDIT_SUBJECT_CHECK
from services.lawyers.verification_states import (
    REJECTED_HAS_REASON_CHECK,
    REJECTION_NOTE_CHECK,
    REJECTION_REASON_CHECK,
    VERIFICATION_STATUS_CHECK,
    VERIFIED_MATCHES_STATUS_CHECK,
    VerificationStatus,
)
from services.notifications.types import (
    NOTIFICATION_TARGET_TYPE_CHECK,
    NOTIFICATION_TYPE_CHECK,
)
from services.requests.states import RequestStatus
from sqlalchemy import (
    ARRAY,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

REQUEST_STATUS_CHECK = "status IN ({})".format(
    ", ".join(f"'{s.value}'" for s in RequestStatus)
)


def _initial_verification_status(context) -> str:
    verified = context.get_current_parameters().get("verified")
    return (
        VerificationStatus.APPROVED if verified else VerificationStatus.NOT_SUBMITTED
    ).value


class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint(PHONE_CHECK, name="ck_users_phone"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    full_name: Mapped[str | None]
    role: Mapped[str]  # client | lawyer | admin
    email: Mapped[str] = mapped_column(unique=True)
    password_hash: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # Set when the user deleted their data (SCRUM-560): the row is a tombstone
    # (anonymized, cannot sign in) kept so consents and audit events stay valid.
    deleted_at: Mapped[datetime | None] = mapped_column(default=None)
    # +201XXXXXXXXX (services.accounts.phone); only the user and admins see it.
    phone: Mapped[str | None] = mapped_column(String(16), default=None)
    # Tokens issued before the last password change are refused (SCRUM-565).
    password_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    # SCRUM-562. Set when the user opens the emailed link (or resets the
    # password, which proves the same). Login does not require it.
    email_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


EMAIL_TOKEN_PURPOSES = ("verify_email", "reset_password")


class EmailToken(Base):
    """One emailed link (SCRUM-562). Only the SHA-256 of the token is stored."""

    __tablename__ = "email_tokens"
    __table_args__ = (
        CheckConstraint(
            "purpose IN ({})".format(", ".join(f"'{p}'" for p in EMAIL_TOKEN_PURPOSES)),
            name="ck_email_tokens_purpose",
        ),
        Index("ix_email_tokens_user_purpose", "user_id", "purpose"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE")
    )
    purpose: Mapped[str] = mapped_column(String(32))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


class RefreshToken(Base):
    """One refresh token (SCRUM-567). Only its SHA-256 is stored.

    A login starts a family; each refresh marks the token used and adds its
    replacement with the same ``family_id`` and ``family_started_at``. Rules
    are in ``app.auth.refresh_tokens``.
    """

    __tablename__ = "refresh_tokens"
    __table_args__ = (
        # get_current_user asks on every request whether a family is revoked.
        # Without this it would read all rows of a long-lived family.
        Index(
            "ix_refresh_tokens_revoked_family_id",
            "family_id",
            postgresql_where=text("revoked_at IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    family_id: Mapped[uuid.UUID] = mapped_column(index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    family_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )
    replaced_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "refresh_tokens.id",
            ondelete="SET NULL",
            name="fk_refresh_tokens_replaced_by_id",
        ),
        unique=True,
        default=None,
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None
    )


class LawyerProfile(Base):
    __tablename__ = "lawyer_profiles"
    __table_args__ = (
        CheckConstraint(
            "rating IS NULL OR rating BETWEEN 1 AND 5", name="ck_lawyer_profiles_rating"
        ),
        CheckConstraint(
            VERIFICATION_STATUS_CHECK, name="ck_lawyer_profiles_verification_status"
        ),
        CheckConstraint(
            REJECTION_REASON_CHECK, name="ck_lawyer_profiles_rejection_reason_code"
        ),
        CheckConstraint(
            VERIFIED_MATCHES_STATUS_CHECK, name="ck_lawyer_profiles_verified_status"
        ),
        CheckConstraint(
            REJECTED_HAS_REASON_CHECK, name="ck_lawyer_profiles_rejected_reason"
        ),
        CheckConstraint(REJECTION_NOTE_CHECK, name="ck_lawyer_profiles_rejection_note"),
        # The admin queue: pending, oldest submitted first.
        Index(
            "ix_lawyer_profiles_pending_submitted_at",
            "submitted_at",
            postgresql_where=text("verification_status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), unique=True)
    niches: Mapped[list[str] | None] = mapped_column(ARRAY(String))
    city: Mapped[str | None]
    fee_min: Mapped[int | None]
    fee_max: Mapped[int | None]
    years_experience: Mapped[int | None]
    bio: Mapped[str | None] = mapped_column(Text)
    verified: Mapped[bool] = mapped_column(default=False)
    verified_at: Mapped[datetime | None] = mapped_column(default=None)
    verified_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
    bar_card_number: Mapped[str | None] = mapped_column(String(64), default=None)
    # 1.0-5.0, one decimal. Used to rank matches (SCRUM-352). Stays NULL outside
    # the seed until reviews exist: SCRUM-579 computes it (with a minimum number
    # of reviews). Matching treats NULL as "no rating" and sorts by the next key.
    rating: Mapped[float | None] = mapped_column(
        Numeric(2, 1, asdecimal=False), default=None
    )
    # SCRUM-548: the review workflow. ``verified`` stays what matching reads; a
    # CHECK keeps them in step (approved <=> verified). A new row's status
    # follows ``verified``, so seeds and tests that set it stay valid.
    verification_status: Mapped[str] = mapped_column(
        String(16),
        default=_initial_verification_status,
        server_default=VerificationStatus.NOT_SUBMITTED.value,
    )
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejection_reason_code: Mapped[str | None] = mapped_column(String(32))
    # Shown to the lawyer; free text from the admin, cleared on delete-my-data.
    rejection_note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class AvailabilitySlot(Base):
    __tablename__ = "availability_slots"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    lawyer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lawyer_profiles.id"))
    weekday: Mapped[int]  # 0 = Monday ... 6 = Sunday (SCRUM-378)
    # Local Africa/Cairo wall-clock times, not UTC (services.availability.slots).
    start_time: Mapped[time]
    end_time: Mapped[time]


class AvailabilityBlock(Base):
    __tablename__ = "availability_blocks"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    lawyer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lawyer_profiles.id"))
    starts_at: Mapped[datetime]
    ends_at: Mapped[datetime]
    reason: Mapped[str | None]  # court, holiday, vacation


class Request(Base):
    __tablename__ = "requests"
    __table_args__ = (
        CheckConstraint(REQUEST_STATUS_CHECK, name="ck_requests_status"),
        # One active (sent/accepted) request per intake (SCRUM-344).
        Index(
            "uq_requests_active_intake",
            "intake_id",
            unique=True,
            postgresql_where=text("status IN ('sent', 'accepted')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    client_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    lawyer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lawyer_profiles.id"))
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id")
    )
    # The intake workflow this request was sent from (SCRUM-344); None for
    # older rows. use_alter: workflows.request_id -> requests is the other way.
    intake_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("workflows.id", use_alter=True, name="fk_requests_intake_id"),
        index=True,
    )
    niche: Mapped[str | None]
    summary: Mapped[dict | None] = mapped_column(JSONB)
    # sent | accepted | declined | expired | cancelled (services.requests.states)
    status: Mapped[str] = mapped_column(
        default=RequestStatus.SENT.value, server_default=RequestStatus.SENT.value
    )
    decline_reason: Mapped[str | None] = mapped_column(Text)
    # SCRUM-550: the platform declined it (the lawyer is no longer available),
    # not the lawyer: it doesn't stop the client sending to them again later.
    declined_by_system: Mapped[bool] = mapped_column(
        default=False, server_default=text("false")
    )
    # When the lawyer accepted or declined (set by SCRUM-347).
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    client_confirmed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Case(Base):
    __tablename__ = "cases"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("requests.id"), unique=True
    )
    lawyer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lawyer_profiles.id"))
    status: Mapped[str] = mapped_column(default="open")  # open | closed
    summary: Mapped[dict | None] = mapped_column(JSONB)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now()
    )


class GuestSession(Base):
    """An anonymous guest using the legal assistant (SCRUM-538).

    Only the SHA-256 of the bearer token is stored, and no IP address.
    ``device_hash`` is the SHA-256 of the browser's device id, kept for the
    per-device AI rate limit. SCRUM-541 deletes idle and expired sessions with
    ``services.guest.deletion.delete_guest_session_data``.
    """

    __tablename__ = "guest_sessions"
    __table_args__ = (
        # Account deletion looks up the sessions a user claimed, and the foreign
        # key does the same; most sessions are never claimed.
        Index(
            "ix_guest_sessions_claimed_by_user_id",
            "claimed_by_user_id",
            postgresql_where=text("claimed_by_user_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    device_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_active_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    # The guest notice accepted in this session (services.legal.registry).
    notice_version: Mapped[str | None] = mapped_column(String(64))
    notice_sha256: Mapped[str | None] = mapped_column(String(64))
    notice_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when an account took over this session's chats (SCRUM-544,
    # services.guest.claim): the token stops working. The row stays until the
    # cleanup job, so the same user can safely repeat the claim.
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claimed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "users.id",
            ondelete="SET NULL",
            name="fk_guest_sessions_claimed_by_user_id",
        )
    )


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        # Exactly one owner: a user, or a guest session (SCRUM-538). Moving a
        # guest's chat to a new account (SCRUM-544) sets user_id and clears
        # guest_session_id in one UPDATE.
        CheckConstraint(
            "(user_id IS NULL) <> (guest_session_id IS NULL)",
            name="ck_conversations_one_owner",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    guest_session_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "guest_sessions.id",
            ondelete="CASCADE",
            name="fk_conversations_guest_session_id",
        ),
        index=True,
    )
    type: Mapped[str]  # qa | intake | case_research
    # use_alter: requests -> conversations -> cases -> requests is a circle
    case_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("cases.id", use_alter=True, name="fk_conversations_case_id")
    )
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    # CASCADE: deleting a guest session removes its conversations, and with
    # them their messages (SCRUM-538). User deletion deletes messages first.
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE")
    )
    sender: Mapped[str]  # user | assistant
    content: Mapped[str] = mapped_column(Text)
    citations: Mapped[list | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    case_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("cases.id"))
    type: Mapped[str]  # contract_review | case_prep | saved_research | upload
    content: Mapped[dict | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(default="draft")  # draft | approved
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Meeting(Base):
    """A booked or cancelled meeting (SCRUM-381). Written only by
    ``services.meetings.service``. The database itself refuses two booked
    meetings at the same time for one lawyer or one client."""

    __tablename__ = "meetings"
    __table_args__ = (
        CheckConstraint("status IN ('booked', 'cancelled')", name="ck_meetings_status"),
        CheckConstraint(
            "status = 'cancelled' OR ends_at > starts_at", name="ck_meetings_times"
        ),
        *(
            ExcludeConstraint(
                (f"{party}_id", "="),
                (text("tsrange(starts_at, ends_at)"), "&&"),
                using="gist",
                where=text("status = 'booked'"),
                name=f"ex_meetings_{party}",
            )
            for party in ("lawyer", "client")
        ),
        Index(
            "uq_meetings_booked_request",
            "request_id",
            unique=True,
            postgresql_where=text("status = 'booked'"),
        ),
        Index("ix_meetings_request_id", "request_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    request_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("requests.id"))
    # Both as on the request, which never changes hands: the constraints above
    # need them in this table.
    client_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    lawyer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("lawyer_profiles.id"))
    starts_at: Mapped[datetime]
    ends_at: Mapped[datetime]
    status: Mapped[str] = mapped_column(default="booked")  # booked | cancelled
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Workflow(Base):
    __tablename__ = "workflows"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    case_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("cases.id"))
    request_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("requests.id"))
    # The chat a workflow started from (intake: the Q&A the client came from).
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("conversations.id"), index=True
    )
    kind: Mapped[str]  # case_prep | scheduling | intake
    status: Mapped[str] = mapped_column(default="pending")
    # pending | running | awaiting_approval | completed | failed
    state: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    actor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    case_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("cases.id"))
    request_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("requests.id"))
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("workflows.id"))
    action: Mapped[str]
    before: Mapped[dict | None] = mapped_column(JSONB)
    after: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Consent(Base):
    __tablename__ = "consents"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    request_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("requests.id"))
    type: Mapped[str]  # terms | privacy | share_summary
    document_version: Mapped[str]
    # SHA-256 of the exact text accepted (SCRUM-558); None for older rows.
    document_sha256: Mapped[str | None] = mapped_column(String(64))
    # Naive UTC, like the rest of the schema. Rows are never updated (trigger).
    consented_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Notification(Base):
    """One in-app notification (SCRUM-570). Written only by
    ``services.notifications.service.notify``. No text is stored: the message
    is rendered when read, from ``type`` and the current names, so deleting a
    user's data also removes their name from other users' notifications."""

    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint(NOTIFICATION_TYPE_CHECK, name="ck_notifications_type"),
        CheckConstraint(
            NOTIFICATION_TARGET_TYPE_CHECK, name="ck_notifications_target_type"
        ),
        CheckConstraint(
            "jsonb_typeof(params) = 'object'", name="ck_notifications_params"
        ),
        # The list, newest first, with (created_at, id) as the cursor.
        Index(
            "ix_notifications_user_id_created_at",
            "user_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
        # The bell's unread count.
        Index(
            "ix_notifications_user_id_unread",
            "user_id",
            postgresql_where=text("read_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    # Set when the target is a request, so deleting a request's data finds it.
    request_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("requests.id"))
    type: Mapped[str] = mapped_column(String(32))
    target_type: Mapped[str] = mapped_column(String(16))
    target_id: Mapped[uuid.UUID | None]
    # Ids and statuses only (services.notifications.templates validates them).
    params: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    # None = unread. Replaces the old is_read flag (SCRUM-570).
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class LegalChunk(Base):
    __tablename__ = "legal_chunks"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source_type: Mapped[str]  # law | ruling
    source_name: Mapped[str]
    article_number: Mapped[str | None]
    source_date: Mapped[date | None]
    text: Mapped[str] = mapped_column(Text)
    url: Mapped[str | None]
    embedding: Mapped[list[float] | None] = mapped_column(Vector(1024))


# --- LLM spending guard (SCRUM-484) ---------------------------------------------

LLM_USAGE_PURPOSE_CHECK = (
    "purpose IN ('chat', 'intake', 'case_summary', 'trial', 'eval', 'other')"
)


class LlmUsage(Base):
    """One row per provider call (services.llm.usage). Written in its own
    transaction, so it is kept even if the request's transaction rolls back."""

    __tablename__ = "llm_usage"
    __table_args__ = (
        CheckConstraint(LLM_USAGE_PURPOSE_CHECK, name="ck_llm_usage_purpose"),
        CheckConstraint(
            "outcome IN ('ok', 'error', 'cut')", name="ck_llm_usage_outcome"
        ),
        Index("ix_llm_usage_user_id_created_at", "user_id", "created_at"),
        Index(
            "ix_llm_usage_guest_session_id_created_at",
            "guest_session_id",
            "created_at",
            postgresql_where=text("guest_session_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    # Kept when the user is deleted: the money was spent either way.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    guest_session_id: Mapped[str | None] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(100))
    purpose: Mapped[str] = mapped_column(String(20))
    prompt_tokens: Mapped[int]
    completion_tokens: Mapped[int]
    total_tokens: Mapped[int]
    cost_usd_micros: Mapped[int] = mapped_column(BigInteger)
    # True when the provider never reported usage (stream cut off, timeout):
    # the tokens are an estimate.
    estimated: Mapped[bool] = mapped_column(default=False, server_default="false")
    outcome: Mapped[str] = mapped_column(String(8), server_default="ok")
    # Naive UTC, like the other timestamp columns; set by the meter's clock.
    created_at: Mapped[datetime] = mapped_column(server_default=func.now(), index=True)


class LlmBudgetAlert(Base):
    """One row per (month, threshold) alert that fired; the unique key makes
    firing idempotent across requests and processes."""

    __tablename__ = "llm_budget_alerts"
    __table_args__ = (
        UniqueConstraint("month", "threshold", name="uq_llm_budget_alerts_month"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    month: Mapped[str] = mapped_column(String(7))  # "2026-12", Africa/Cairo
    threshold: Mapped[int]  # percent: 80 or 100
    spend_usd_micros: Mapped[int] = mapped_column(BigInteger)
    budget_usd_micros: Mapped[int] = mapped_column(BigInteger)
    fired_at: Mapped[datetime] = mapped_column(server_default=func.now())


class RedactionPlaceholder(Base):
    """One placeholder of a conversation or case (SCRUM-532), e.g. "[شخص_1]"
    for a client's name. Written by services.llm.redaction.store in its own
    transaction. SCRUM-534 encrypts ``original_value`` (only through
    ``store._seal``/``store._open``); SCRUM-560 deletes the rows of a
    conversation/case by (scope_type, scope_id). No foreign key: scope_id
    points at conversations or cases depending on scope_type."""

    __tablename__ = "redaction_placeholders"
    __table_args__ = (
        CheckConstraint(
            "scope_type IN ('conversation', 'case')",
            name="ck_redaction_placeholders_scope_type",
        ),
        UniqueConstraint(
            "scope_type",
            "scope_id",
            "placeholder",
            name="uq_redaction_placeholders_placeholder",
        ),
        UniqueConstraint(
            "scope_type",
            "scope_id",
            "entity_type",
            "lookup_key",
            name="uq_redaction_placeholders_value",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    scope_type: Mapped[str] = mapped_column(String(16))
    scope_id: Mapped[uuid.UUID]
    entity_type: Mapped[str] = mapped_column(String(32))
    placeholder: Mapped[str] = mapped_column(String(64))
    original_value: Mapped[str] = mapped_column(Text)
    # SHA-256 hex of the normalised value (services.llm.redaction.normalize).
    lookup_key: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class CreditAccount(Base):
    """One per subject: a user, or a guest session (SCRUM-542). The balance is
    only changed with the row locked, together with a ``credit_ledger`` row
    (services.credits.service)."""

    __tablename__ = "credit_accounts"
    __table_args__ = (
        CheckConstraint("balance >= 0", name="ck_credit_accounts_balance"),
        CheckConstraint(CREDIT_SUBJECT_CHECK, name="ck_credit_accounts_subject"),
        UniqueConstraint("user_id", name="uq_credit_accounts_user_id"),
        UniqueConstraint(
            "guest_session_id", name="uq_credit_accounts_guest_session_id"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    # Null after the user deleted their data; the rows stay for accounting.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    guest_session_id: Mapped[str | None] = mapped_column(String(64))
    balance: Mapped[int] = mapped_column(default=0, server_default="0")
    period: Mapped[str | None] = mapped_column(String(7))
    # Questions charged and not settled yet: ledger key -> when (UTC, ISO). One
    # left here by a restart is given back at the account's next use.
    open_charges: Mapped[dict[str, str]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class CreditLedger(Base):
    """Append-only (a trigger refuses UPDATE and DELETE, except clearing
    ``note`` on delete-my-data): every change of a credit balance."""

    __tablename__ = "credit_ledger"
    __table_args__ = (
        CheckConstraint("delta <> 0", name="ck_credit_ledger_delta"),
        CheckConstraint("balance_after >= 0", name="ck_credit_ledger_balance"),
        CheckConstraint(CREDIT_REASON_CHECK, name="ck_credit_ledger_reason"),
        CheckConstraint(
            "note IS NULL OR char_length(note) <= 500", name="ck_credit_ledger_note"
        ),
        UniqueConstraint(
            "account_id", "idempotency_key", name="uq_credit_ledger_account_key"
        ),
        Index(
            "ix_credit_ledger_account_id_created_at",
            "account_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("credit_accounts.id", ondelete="RESTRICT")
    )
    delta: Mapped[int]
    reason: Mapped[str] = mapped_column(String(16))
    balance_after: Mapped[int]
    ref_type: Mapped[str | None] = mapped_column(String(32))
    ref_id: Mapped[uuid.UUID | None]
    idempotency_key: Mapped[str] = mapped_column(String(80))
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )
