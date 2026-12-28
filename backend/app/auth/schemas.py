"""Pydantic schemas for authentication and user payloads."""

import unicodedata
import uuid
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    computed_field,
    field_validator,
)

from app.auth.email import normalize_email
from app.core.timestamps import UTCDateTime

MAX_PASSWORD_LENGTH = 128


class UserRegister(BaseModel):
    """Payload for registering a new client or lawyer user."""

    email: EmailStr
    password: str = Field(min_length=8, max_length=MAX_PASSWORD_LENGTH, repr=False)
    full_name: str = Field(min_length=1, max_length=200)
    role: Literal["client", "lawyer"]
    # SCRUM-558: two separate, explicit consents, and the versions the user
    # was shown (GET /legal/terms, /legal/privacy). Missing or false: 422.
    accept_terms: Literal[True]
    accept_privacy: Literal[True]
    terms_version: str = Field(min_length=1, max_length=64)
    privacy_version: str = Field(min_length=1, max_length=64)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, v: Any) -> Any:
        if isinstance(v, str):
            return normalize_email(v)
        return v

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, v: str) -> str:
        if any(unicodedata.category(character) == "Cc" for character in v):
            raise ValueError("full_name must not contain control characters")
        stripped = v.strip()
        if not stripped:
            raise ValueError("full_name must not be empty or whitespace only")
        return stripped


class UserLogin(BaseModel):
    """Payload for user login."""

    email: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH, repr=False)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, v: Any) -> Any:
        if isinstance(v, str):
            normalized = normalize_email(v, allow_special_use=True)
            if any(unicodedata.category(character) == "Cc" for character in normalized):
                raise ValueError("email must not contain control characters")
            return normalized
        return v


class TokenResponse(BaseModel):
    """Response of login, refresh and password change: a new token pair."""

    access_token: str = Field(repr=False)
    token_type: str = "bearer"
    expires_in: int
    # SCRUM-567: single use; exchange it at POST /auth/refresh.
    refresh_token: str = Field(repr=False)
    refresh_expires_in: int


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: str = Field(min_length=1, max_length=512, repr=False)


class UserResponse(BaseModel):
    """Public representation of an authenticated user."""

    id: uuid.UUID
    email: str
    full_name: str | None
    role: str
    created_at: UTCDateTime
    email_verified_at: UTCDateTime | None = Field(default=None, exclude=True)

    model_config = ConfigDict(from_attributes=True)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def email_verified(self) -> bool:
        """SCRUM-562: the user opened the emailed verification link."""
        return self.email_verified_at is not None


class MeResponse(UserResponse):
    """``/auth/me``: plus which documents (terms, privacy) the user must accept
    before using the app; empty when nothing is missing."""

    consent_required: list[str]


# --- email verification and password reset (SCRUM-562) ----------------------

MAX_EMAILED_TOKEN_LENGTH = 512


class EmailOnlyRequest(BaseModel):
    """``/auth/forgot-password`` and ``/auth/resend-verification``."""

    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=1, max_length=320)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, v: Any) -> Any:
        if isinstance(v, str):
            normalized = normalize_email(v, allow_special_use=True)
            if any(unicodedata.category(character) == "Cc" for character in normalized):
                raise ValueError("email must not contain control characters")
            return normalized
        return v


class VerifyEmailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1, max_length=MAX_EMAILED_TOKEN_LENGTH, repr=False)


class ResetPasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1, max_length=MAX_EMAILED_TOKEN_LENGTH, repr=False)
    new_password: str = Field(min_length=8, max_length=MAX_PASSWORD_LENGTH, repr=False)


class MessageResponse(BaseModel):
    """A short result for the user, Arabic first."""

    message_ar: str
    message: str
