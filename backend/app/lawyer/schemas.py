"""Pydantic schemas for lawyer portal endpoints."""

import unicodedata
import uuid
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from services.lawyers.profile import (
    BAR_CARD_MAX,
    BIO_MAX,
    CITY_MAX,
    FEE_MAX,
    FULL_NAME_MAX,
    FULL_NAME_MIN,
    MAX_NICHES,
    NICHE_KEYS,
    YEARS_MAX,
)
from services.lawyers.verification import documents_expire_at
from services.lawyers.verification_states import RejectionReason, VerificationStatus
from services.requests.service import DECLINE_REASON_MAX_LENGTH
from services.requests.states import RequestStatus

from app.client.schemas import LawyerSummaryResponse
from app.core.timestamps import UTCDateTime
from app.db.models import LawyerProfile, User
from app.meetings.schemas import MeetingResponse


class LawyerRequestResponse(BaseModel):
    """Lawyer representation of an incoming client request.

    Privacy (SCRUM-358): a lawyer sees only the approved summary snapshot
    (``summary``), never the intake transcript, chat messages, edit history or
    anything from before approval. Don't add conversation_id or similar here.
    The summary is there only while the request waits for an answer or after it
    was accepted: not once it was declined, cancelled or expired (SCRUM-575).
    """

    id: uuid.UUID
    client_id: uuid.UUID
    niche: str | None
    summary: dict[str, Any] | None
    status: RequestStatus
    decline_reason: str | None
    created_at: UTCDateTime
    # SCRUM-347
    intake_id: uuid.UUID | None
    responded_at: UTCDateTime | None
    # SCRUM-359: the case opened when the lawyer accepted; null otherwise.
    case_id: uuid.UUID | None = None
    # SCRUM-381: the booked meeting, or the last cancelled one.
    meeting: MeetingResponse | None = None

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="after")
    def _hide_summary_once_closed(self) -> Self:
        if self.status not in (RequestStatus.SENT, RequestStatus.ACCEPTED):
            self.summary = None
        return self


class DeclineRequestBody(BaseModel):
    """Optional reason shown to the client; blank means no reason."""

    reason: str | None = None

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        if len(value) > DECLINE_REASON_MAX_LENGTH:
            raise ValueError(
                f"reason must be at most {DECLINE_REASON_MAX_LENGTH} characters"
            )
        if "\x00" in value:
            raise ValueError("reason contains an invalid character")
        return value or None


class LawyerCaseResponse(BaseModel):
    """Lawyer representation of an assigned case.

    ``client_name`` / ``client_email`` (SCRUM-360): a case exists only after
    the lawyer accepted the request, and the lawyer then needs to reach the
    client. The client is told before sending a request that the lawyer sees
    their name and email once the request is accepted. Never added to
    ``LawyerRequestResponse`` (before acceptance).
    """

    id: uuid.UUID
    request_id: uuid.UUID
    lawyer_id: uuid.UUID
    status: str
    summary: dict[str, Any] | None
    notes: str | None
    created_at: UTCDateTime
    updated_at: UTCDateTime
    client_name: str | None = None
    client_email: str | None = None

    model_config = ConfigDict(from_attributes=True)


class LawyerConversationResponse(BaseModel):
    """Lawyer representation of a conversation linked to case work."""

    id: uuid.UUID
    user_id: uuid.UUID
    type: str
    case_id: uuid.UUID | None
    created_at: UTCDateTime

    model_config = ConfigDict(from_attributes=True)


class UpdateCaseNotesRequest(BaseModel):
    """Payload for updating notes on a case."""

    notes: str


# --- Lawyer profile (SCRUM-350) ----------------------------------------------


class LawyerProfileResponse(LawyerSummaryResponse):
    """The lawyer's own profile: the card clients see, plus ``verified`` and
    the bar card number the admin checks (SCRUM-548)."""

    verified: bool
    bar_card_number: str | None

    @classmethod
    def of(cls, profile: LawyerProfile, user: User, **extra: Any) -> Self:
        return cls(
            id=profile.id,
            full_name=user.full_name,
            niches=profile.niches or [],
            city=profile.city,
            fee_min=profile.fee_min,
            fee_max=profile.fee_max,
            years_experience=profile.years_experience,
            bio=profile.bio,
            verified=profile.verified,
            bar_card_number=profile.bar_card_number,
            **extra,
        )


def _text(value: str, field: str, max_len: int, *, single_line: bool) -> str:
    value = value.strip()
    if "\x00" in value or (
        single_line and any(unicodedata.category(c) == "Cc" for c in value)
    ):
        raise ValueError(f"{field} contains an invalid character")
    if len(value) > max_len:
        raise ValueError(f"{field} must be at most {max_len} characters")
    return value


class UpdateLawyerProfileRequest(BaseModel):
    """Partial update: only the fields sent change. ``null`` clears an optional
    field; ``full_name`` and ``niches`` can't be cleared. ``verified`` and any
    other field are rejected (422)."""

    model_config = ConfigDict(extra="forbid")

    full_name: str | None = None
    niches: list[str] | None = Field(default=None, min_length=1, max_length=MAX_NICHES)
    city: str | None = None
    fee_min: int | None = Field(default=None, ge=0, le=FEE_MAX, strict=True)
    fee_max: int | None = Field(default=None, ge=0, le=FEE_MAX, strict=True)
    years_experience: int | None = Field(default=None, ge=0, le=YEARS_MAX, strict=True)
    bio: str | None = None
    # full_name and bar_card_number can't change while the verification is
    # pending or approved (409): the admin checked the ID against them.
    bar_card_number: str | None = None

    @field_validator("full_name")
    @classmethod
    def _full_name(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("full_name can't be cleared")
        value = _text(value, "full_name", FULL_NAME_MAX, single_line=True)
        if len(value) < FULL_NAME_MIN:
            raise ValueError(f"full_name must be at least {FULL_NAME_MIN} characters")
        return value

    @field_validator("niches")
    @classmethod
    def _niches(cls, value: list[str] | None) -> list[str]:
        if value is None:
            raise ValueError("niches can't be cleared")
        unknown = [v for v in value if v not in NICHE_KEYS]
        if unknown:
            raise ValueError(f"unknown niche keys; allowed: {', '.join(NICHE_KEYS)}")
        if len(set(value)) != len(value):
            raise ValueError("niches must not repeat")
        return value

    @field_validator("city")
    @classmethod
    def _city(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _text(value, "city", CITY_MAX, single_line=True) or None

    @field_validator("bio")
    @classmethod
    def _bio(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _text(value, "bio", BIO_MAX, single_line=False) or None

    @field_validator("bar_card_number")
    @classmethod
    def _bar_card_number(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _text(value, "bar_card_number", BAR_CARD_MAX, single_line=True) or None


# --- verification (SCRUM-548) ------------------------------------------------


class VerificationDocuments(BaseModel):
    """Which images are on file. The images themselves never go back to the
    lawyer; only admins can open them."""

    bar_card: bool
    id_front: bool
    id_back: bool
    selfie: bool


class VerificationStateResponse(BaseModel):
    """``GET /lawyer/verification``. ``rejection_reason_code`` and
    ``rejection_note`` are set only while rejected."""

    status: VerificationStatus
    submitted_at: UTCDateTime | None
    decided_at: UTCDateTime | None
    rejection_reason_code: RejectionReason | None
    rejection_note: str | None
    documents: VerificationDocuments
    # Rejected only: the images are deleted at this time unless the lawyer
    # submits again; after it, every image must be uploaded again (SCRUM-556).
    documents_expire_at: UTCDateTime | None

    @classmethod
    def of(
        cls, profile: LawyerProfile, documents: dict[str, bool], retention_days: int
    ) -> Self:
        return cls(
            status=profile.verification_status,
            submitted_at=profile.submitted_at,
            decided_at=profile.decided_at,
            rejection_reason_code=profile.rejection_reason_code,
            rejection_note=profile.rejection_note,
            documents=VerificationDocuments(**documents),
            documents_expire_at=documents_expire_at(profile, retention_days),
        )
