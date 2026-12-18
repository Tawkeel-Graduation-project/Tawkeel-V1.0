"""Schemas for admin endpoints."""

import unicodedata
import uuid
from datetime import date
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from services.credits.types import NOTE_MAX
from services.lawyers.verification_states import (
    REJECTION_NOTE_MAX,
    RejectionReason,
    VerificationStatus,
)

from app.core.timestamps import UTCDateTime
from app.lawyer.schemas import LawyerProfileResponse, VerificationDocuments


class AdminLawyerResponse(LawyerProfileResponse):
    """A lawyer profile as an admin sees it: the lawyer's own view plus how to
    reach them and when they registered."""

    email: str
    created_at: UTCDateTime
    # The review (SCRUM-548); ``verified`` is still what clients' lists use.
    verification_status: VerificationStatus
    submitted_at: UTCDateTime | None
    decided_at: UTCDateTime | None
    rejection_reason_code: RejectionReason | None


class VerificationQueueItem(BaseModel):
    """``GET /admin/verification/queue``: one pending lawyer."""

    profile_id: uuid.UUID
    full_name: str | None
    email: str
    bar_card_number: str | None
    city: str | None
    niches: list[str]
    submitted_at: UTCDateTime | None
    documents: VerificationDocuments


class RejectVerificationRequest(BaseModel):
    """The lawyer sees ``reason_code`` and ``note``; ``other`` needs a note.
    The note is never written to the audit log."""

    model_config = ConfigDict(extra="forbid")

    reason_code: RejectionReason
    note: str | None = Field(default=None, max_length=REJECTION_NOTE_MAX)

    @field_validator("note")
    @classmethod
    def _note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if any(unicodedata.category(c) == "Cc" and c not in "\n\t" for c in value):
            raise ValueError("note contains an invalid character")
        return value or None

    @model_validator(mode="after")
    def _other_needs_a_note(self) -> Self:
        if self.reason_code is RejectionReason.OTHER and not self.note:
            raise ValueError("reason_code 'other' needs a note")
        return self


# --- LLM usage (SCRUM-484). Money is a decimal string in USD, 6 places. -------


class UsageTotals(BaseModel):
    calls: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: str
    estimated_calls: int


class UsageDay(UsageTotals):
    date: date
    by_purpose: dict[str, UsageTotals]


class DailyUsageResponse(BaseModel):
    timezone: str
    from_: date = Field(serialization_alias="from")
    to: date
    days: list[UsageDay]


class BudgetAlertResponse(BaseModel):
    threshold: int
    spend_usd: str
    budget_usd: str
    fired_at: UTCDateTime


class UsageStatusResponse(BaseModel):
    month: str
    timezone: str
    spend_usd: str
    budget_usd: str
    # None when no monthly budget is set.
    percent: float | None
    alerts_fired: list[BudgetAlertResponse]
    user_daily_token_limit: int


class GrantCreditsRequest(BaseModel):
    """An admin grant of free questions (SCRUM-542)."""

    model_config = ConfigDict(extra="forbid")

    user_id: uuid.UUID
    amount: int = Field(ge=1, le=1000, strict=True)
    # Shown to the user in their ledger; never written to the audit log.
    note: str | None = Field(default=None, max_length=NOTE_MAX)

    @field_validator("note")
    @classmethod
    def _note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if any(unicodedata.category(c) == "Cc" for c in value):
            raise ValueError("note must be one line without control characters")
        return value or None


class GrantCreditsResponse(BaseModel):
    user_id: uuid.UUID
    granted: int
    balance: int
