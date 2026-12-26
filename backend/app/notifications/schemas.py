"""Notification API responses (SCRUM-570)."""

import uuid

from pydantic import BaseModel
from services.notifications.types import NotificationType, TargetType

from app.core.timestamps import UTCDateTime


class NotificationResponse(BaseModel):
    id: uuid.UUID
    type: NotificationType
    message: str  # Arabic, rendered on the server when read (never stored)
    link: str  # frontend path for the signed-in user's role
    target_type: TargetType
    target_id: uuid.UUID | None
    is_read: bool
    created_at: UTCDateTime


class NotificationListResponse(BaseModel):
    """Newest first. Pass ``next_before`` as ``before`` for the next page;
    null when there are no more."""

    items: list[NotificationResponse]
    next_before: uuid.UUID | None


class UnreadCountResponse(BaseModel):
    unread: int


class ReadAllResponse(BaseModel):
    updated: int
