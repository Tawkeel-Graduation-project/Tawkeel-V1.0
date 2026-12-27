"""Account settings payloads (SCRUM-565)."""

import unicodedata
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator
from services.accounts.phone import normalize_phone
from services.lawyers.profile import FULL_NAME_MAX, FULL_NAME_MIN

from app.auth.schemas import MAX_PASSWORD_LENGTH
from app.core.timestamps import UTCDateTime

# Relative to the API base URL the client uses (with or without /v1).
CONSENTS_URL = "/me/consents"
DELETE_DATA_URL = "/me/delete-data"


class AccountResponse(BaseModel):
    """The signed-in user's own account. The only response with ``phone``."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    full_name: str | None
    phone: str | None
    role: str
    created_at: UTCDateTime
    consents_url: str = CONSENTS_URL
    delete_data_url: str = DELETE_DATA_URL


class UpdateAccountRequest(BaseModel):
    """Partial update: only the fields sent change. Any other field is 422.

    TODO(SCRUM-565, needs PR #552): changing ``email`` waits for email
    verification; until then ``email`` here is an unknown field (422).
    """

    model_config = ConfigDict(extra="forbid")

    full_name: str | None = None
    # null or "" clears it.
    phone: str | None = None

    @field_validator("full_name")
    @classmethod
    def _full_name(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("full_name can't be cleared")
        if any(unicodedata.category(c) == "Cc" for c in value):
            raise ValueError("full_name must not contain control characters")
        value = value.strip()
        if not FULL_NAME_MIN <= len(value) <= FULL_NAME_MAX:
            raise ValueError(
                f"full_name must be {FULL_NAME_MIN}-{FULL_NAME_MAX} characters"
            )
        return value

    @field_validator("phone")
    @classmethod
    def _phone(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return normalize_phone(value)


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1, max_length=1024, repr=False)
    # Same rules as registration.
    new_password: str = Field(min_length=8, max_length=MAX_PASSWORD_LENGTH, repr=False)
