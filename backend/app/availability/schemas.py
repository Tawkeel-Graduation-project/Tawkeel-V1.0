"""Weekly slots and time-off blocks as the API sends and receives them (SCRUM-378).

Slot times are local Africa/Cairo wall-clock times ``"HH:MM"`` and ``weekday``
is 0 = Monday ... 6 = Sunday. Block instants are timezone-aware on input and
UTC ("Z") on output.
"""

import uuid
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from services.availability.service import BLOCK_REASON_MAX
from services.availability.slots import MAX_SLOTS, TIMEZONE, WeeklySlot

from app.core.timestamps import UTCDateTime

HHMM = Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$", examples=["09:30"])]


class WeeklySlotBody(BaseModel):
    """One weekly slot: ``{"weekday": 0, "start": "10:00", "end": "14:00"}``."""

    model_config = ConfigDict(extra="forbid")

    weekday: int = Field(ge=0, le=6, description="0 = Monday ... 6 = Sunday")
    start: HHMM
    end: HHMM

    def to_slot(self) -> WeeklySlot:
        return WeeklySlot.parse(self.weekday, self.start, self.end)

    @classmethod
    def of(cls, slot: WeeklySlot) -> "WeeklySlotBody":
        return cls(**slot.as_dict())


class AvailabilitySlotResponse(WeeklySlotBody):
    id: uuid.UUID


class ReplaceSlotsRequest(BaseModel):
    """The lawyer's whole weekly set; it replaces the stored one."""

    model_config = ConfigDict(extra="forbid")

    slots: list[WeeklySlotBody] = Field(max_length=MAX_SLOTS)


class CreateBlockRequest(BaseModel):
    """Time off. Both instants need an offset (e.g. ``+02:00`` or ``Z``)."""

    model_config = ConfigDict(extra="forbid")

    start_at: AwareDatetime
    end_at: AwareDatetime
    reason: str | None = Field(default=None, max_length=BLOCK_REASON_MAX)


class BlockResponse(BaseModel):
    id: uuid.UUID
    start_at: UTCDateTime
    end_at: UTCDateTime
    reason: str | None


class AvailabilityResponse(BaseModel):
    timezone: str = TIMEZONE
    slots: list[AvailabilitySlotResponse]
    blocks: list[BlockResponse]
