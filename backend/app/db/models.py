import uuid
from datetime import date, datetime, time

from pgvector.sqlalchemy import Vector
from services.requests.states import RequestStatus
from sqlalchemy import (
    ARRAY,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

REQUEST_STATUS_CHECK = "status IN ({})".format(
    ", ".join(f"'{s.value}'" for s in RequestStatus)
)


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    full_name: Mapped[str | None]
    role: Mapped[str]  # client | lawyer | admin
    email: Mapped[str] = mapped_column(unique=True)
    password_hash: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class LawyerProfile(Base):
    __tablename__ = "lawyer_profiles"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), unique=True)
    niches: Mapped[list[str] | None] = mapped_column(ARRAY(String))
    city: Mapped[str | None]
    fee_min: Mapped[int | None]
    fee_max: Mapped[int | None]
    years_experience: Mapped[int | None]
    bio: Mapped[str | None] = mapped_column(Text)
    verified: Mapped[bool] = mapped_column(default=False)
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


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    type: Mapped[str]  # qa | intake | case_research
    # use_alter: requests -> conversations -> cases -> requests is a circle
    case_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("cases.id", use_alter=True, name="fk_conversations_case_id")
    )
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"))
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
    __tablename__ = "meetings"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    request_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("requests.id"))
    starts_at: Mapped[datetime]
    ends_at: Mapped[datetime]
    status: Mapped[str] = mapped_column(default="booked")  # booked | cancelled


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
    __tablename__ = "notifications"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    request_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("requests.id"))
    type: Mapped[str]
    message: Mapped[str] = mapped_column(Text)
    is_read: Mapped[bool] = mapped_column(default=False)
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
