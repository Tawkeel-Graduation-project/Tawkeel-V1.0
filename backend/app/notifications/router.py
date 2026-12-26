"""In-app notifications for any signed-in role (SCRUM-570).

Users see and mark only their own rows. "Within seconds" is polling: the bell
calls ``GET /notifications/unread-count`` every ``POLL_INTERVAL_SECONDS`` and
loads the list when opened. Both are rate-limited per user, the count more
tightly than the rest.
"""

import uuid
from functools import lru_cache

from fastapi import APIRouter, Depends, HTTPException, Query, status
from services.notifications.service import (
    LIST_DEFAULT_LIMIT,
    LIST_MAX_LIMIT,
    UnknownCursorError,
    link_for,
    list_notifications,
    mark_all_read,
    mark_read,
    messages_for,
    unread_count,
)
from sqlalchemy.orm import Session

from app.auth.ai_rate_limit import AI_RATE_LIMIT_MESSAGE_AR, AIRateLimiter
from app.auth.dependencies import get_current_user
from app.db.models import Notification, User
from app.db.session import get_db
from app.notifications.schemas import (
    NotificationListResponse,
    NotificationResponse,
    ReadAllResponse,
    UnreadCountResponse,
)

POLL_INTERVAL_SECONDS = 15
# 15 s polling is 4 calls a minute per tab: 20 leaves room for a few tabs.
COUNT_LIMIT_PER_MINUTE = 20
# List, read and read-all together.
OTHER_LIMIT_PER_MINUTE = 60

router = APIRouter()


@lru_cache
def get_count_rate_limiter() -> AIRateLimiter:
    return AIRateLimiter(max_requests=COUNT_LIMIT_PER_MINUTE, window_seconds=60)


@lru_cache
def get_notifications_rate_limiter() -> AIRateLimiter:
    return AIRateLimiter(max_requests=OTHER_LIMIT_PER_MINUTE, window_seconds=60)


def _check(limiter: AIRateLimiter, key: str) -> None:
    retry_after = limiter.check(key)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "rate_limited",
                "message_ar": AI_RATE_LIMIT_MESSAGE_AR,
                "retryable": True,
            },
            headers={"Retry-After": str(retry_after)},
        )


def limit_count(
    user: User = Depends(get_current_user),
    limiter: AIRateLimiter = Depends(get_count_rate_limiter),
) -> None:
    _check(limiter, f"notifications:count:{user.id}")


def limit_other(
    user: User = Depends(get_current_user),
    limiter: AIRateLimiter = Depends(get_notifications_rate_limiter),
) -> None:
    _check(limiter, f"notifications:other:{user.id}")


def _item(notification: Notification, role: str, message: str) -> NotificationResponse:
    return NotificationResponse(
        id=notification.id,
        type=notification.type,
        message=message,
        link=link_for(notification, role),
        target_type=notification.target_type,
        target_id=notification.target_id,
        is_read=notification.read_at is not None,
        created_at=notification.created_at,
    )


@router.get(
    "",
    response_model=NotificationListResponse,
    dependencies=[Depends(limit_other)],
)
def get_notifications(
    unread_only: bool = False,
    limit: int = Query(default=LIST_DEFAULT_LIMIT, ge=1, le=LIST_MAX_LIMIT),
    before: uuid.UUID | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> NotificationListResponse:
    """The user's notifications, newest first. ``before``: ``next_before`` from
    the previous page (400 if it is not one of the user's notifications)."""
    try:
        page = list_notifications(
            db, user.id, unread_only=unread_only, limit=limit, before=before
        )
    except UnknownCursorError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unknown cursor") from exc
    messages = messages_for(db, page.items, user.role)
    return NotificationListResponse(
        items=[_item(n, user.role, messages[n.id]) for n in page.items],
        next_before=page.next_before,
    )


@router.get(
    "/unread-count",
    response_model=UnreadCountResponse,
    dependencies=[Depends(limit_count)],
)
def get_unread_count(
    db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> UnreadCountResponse:
    """What the bell polls: one indexed count."""
    return UnreadCountResponse(unread=unread_count(db, user.id))


@router.post(
    "/read-all",
    response_model=ReadAllResponse,
    dependencies=[Depends(limit_other)],
)
def read_all(
    db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> ReadAllResponse:
    updated = mark_all_read(db, user.id)
    db.commit()
    return ReadAllResponse(updated=updated)


@router.post(
    "/{notification_id}/read",
    response_model=NotificationResponse,
    dependencies=[Depends(limit_other)],
)
def read_one(
    notification_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> NotificationResponse:
    """Idempotent. Someone else's notification is 404, like a missing one, so
    ids can't be probed."""
    notification = mark_read(db, user.id, notification_id)
    if notification is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Notification not found")
    db.commit()
    return _item(
        notification,
        user.role,
        messages_for(db, [notification], user.role)[notification.id],
    )
