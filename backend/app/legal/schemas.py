"""Schemas for the legal texts and consent endpoints (SCRUM-558)."""

import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.core.timestamps import UTCDateTime


class LegalTextResponse(BaseModel):
    doc: str
    version: str
    text: str  # Markdown, Arabic
    sha256: str


class AcceptConsentRequest(BaseModel):
    """Accept the current terms or privacy notice (share_summary is accepted on
    approve and send)."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["terms", "privacy"]
    version: str = Field(min_length=1, max_length=64)


class ConsentResponse(BaseModel):
    id: uuid.UUID
    type: str
    version: str
    sha256: str | None  # None for records made before SCRUM-558
    accepted_at: UTCDateTime
    request_id: uuid.UUID | None
