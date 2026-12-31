"""Meetings as the API sends and receives them (SCRUM-381)."""

import uuid
from datetime import UTC, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from services.meetings.slots import MEETING_LENGTH

from app.core.timestamps import UTCDateTime


class BookMeetingBody(BaseModel):
    """The start time the client picked; the server sets the end."""

    model_config = ConfigDict(extra="forbid")

    starts_at: AwareDatetime = Field(
        description="On the hour or half hour, with an offset or Z"
    )

    @field_validator("starts_at")
    @classmethod
    def _on_the_half_hour(cls, value: datetime) -> datetime:
        try:
            value = value.astimezone(UTC)
            value + MEETING_LENGTH
        except OverflowError:
            raise ValueError("starts_at is out of range") from None
        if value.minute % 30 or value.second or value.microsecond:
            raise ValueError("starts_at must be on the hour or half hour")
        return value


class MeetingResponse(BaseModel):
    id: uuid.UUID
    request_id: uuid.UUID
    starts_at: UTCDateTime
    ends_at: UTCDateTime
    status: Literal["booked", "cancelled"]

    model_config = ConfigDict(from_attributes=True)
