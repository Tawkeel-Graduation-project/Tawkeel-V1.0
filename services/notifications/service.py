"""Write, read and mark in-app notifications (SCRUM-570).

``notify`` is the only way rows are written; SCRUM-571 calls it from the
request and verification flows. It adds to the caller's transaction and never
commits, so a notification is saved only if the event it reports is.

No text is stored. ``messages_for`` renders it when read, from the type and
the names as they are now: a deleted user is never named (SCRUM-560). Name
rule (same as the rest of the app): a client always sees the lawyer's name; a
lawyer sees the client's name only while the request is accepted.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select, tuple_, update
from sqlalchemy.orm import Session, aliased

from app.db.models import LawyerProfile, Notification, Request, User
from services.notifications.templates import (
    TARGETS,
    NotificationError,
    render,
    validate_params,
)
from services.notifications.types import NotificationType, TargetType
from services.requests.states import RequestStatus

LIST_DEFAULT_LIMIT = 20
LIST_MAX_LIMIT = 50


class UnknownCursorError(LookupError):
    """``before`` is not one of the user's notifications."""


def _own_request(db: Session, receiver: User, request_id: uuid.UUID | None) -> Request:
    """The request, which must be the receiver's."""
    req = db.get(Request, request_id) if request_id else None
    if req is None:
        raise NotificationError("target request not found")
    if receiver.role == "client":
        owner = req.client_id
    else:
        profile = db.get(LawyerProfile, req.lawyer_id)
        owner = profile.user_id if profile else None
    if owner != receiver.id:
        raise NotificationError("the request is not the receiver's")
    return req


def notify(
    db: Session,
    user_id: uuid.UUID,
    type: str,
    target_type: str,
    target_id: uuid.UUID | None,
    params: dict | None = None,
) -> Notification | None:
    """Add one notification for ``user_id`` to the caller's transaction.

    Raises NotificationError for an unknown type, a type not sent to this
    receiver's role, the wrong target type, a target that is not the
    receiver's, or params that are not ids/codes. A cancelled meeting may have
    no target: its request went with the client's account (SCRUM-381). Returns
    None, writing nothing, when the receiver deleted their account.
    """
    try:
        kind = NotificationType(type)
        target = TargetType(target_type)
    except ValueError as exc:
        raise NotificationError(str(exc)) from None
    if TARGETS[kind] != target:
        raise NotificationError(f"{kind} points at a {TARGETS[kind]}, not {target}")
    stored = validate_params(target, params or {})
    receiver = db.get(User, user_id)
    if receiver is None:
        raise NotificationError("receiver not found")
    if receiver.deleted_at is not None:
        return None

    render(kind, receiver.role)  # this type is sent to this role
    request_id = None
    if target_id is None and kind is NotificationType.MEETING_CANCELLED:
        pass
    elif target is TargetType.REQUEST:
        req = _own_request(db, receiver, target_id)
        request_id = req.id
        if req.intake_id is not None:
            stored["intake_id"] = str(req.intake_id)
    elif target is TargetType.VERIFICATION:
        profile = db.get(LawyerProfile, target_id) if target_id else None
        if profile is None or profile.user_id != receiver.id:
            raise NotificationError("the lawyer profile is not the receiver's")

    notification = Notification(
        user_id=receiver.id,
        request_id=request_id,
        type=kind.value,
        target_type=target.value,
        target_id=target_id,
        params=stored,
    )
    db.add(notification)
    return notification


def _names(
    db: Session, request_ids: set[uuid.UUID], role: str
) -> dict[uuid.UUID, str | None]:
    """For each request, the other party's current name if ``role`` may see it."""
    if not request_ids:
        return {}
    client, lawyer = aliased(User), aliased(User)
    rows = db.execute(
        select(
            Request.id,
            Request.status,
            client.full_name,
            client.deleted_at,
            lawyer.full_name,
            lawyer.deleted_at,
        )
        .join(client, client.id == Request.client_id)
        .join(LawyerProfile, LawyerProfile.id == Request.lawyer_id)
        .join(lawyer, lawyer.id == LawyerProfile.user_id)
        .where(Request.id.in_(request_ids))
    )
    names: dict[uuid.UUID, str | None] = {}
    for rid, status, c_name, c_deleted, l_name, l_deleted in rows:
        if role == "client":
            names[rid] = l_name if l_deleted is None else None
        elif role == "lawyer" and status == RequestStatus.ACCEPTED:
            names[rid] = c_name if c_deleted is None else None
    return names


def messages_for(
    db: Session, notifications: list[Notification], role: str
) -> dict[uuid.UUID, str]:
    """The Arabic text of each notification for its receiver, rendered now
    (one query for the names of the whole page)."""
    names = _names(db, {n.request_id for n in notifications if n.request_id}, role)
    return {
        n.id: render(NotificationType(n.type), role, names.get(n.request_id), n.params)
        for n in notifications
    }


def link_for(notification: Notification, role: str) -> str:
    """The frontend page for the receiver (paths from frontend/src/app)."""
    target = notification.target_type
    target_id = notification.target_id
    if role == "client":
        if target == TargetType.REQUEST:
            intake_id = (notification.params or {}).get("intake_id")
            # Requests from before intakes existed have no page of their own.
            return f"/client/requests/{intake_id}" if intake_id else "/client/requests"
        if target == TargetType.INTAKE and target_id:
            return f"/client/requests/{target_id}"
        if target == TargetType.PROFILE:
            return "/client/profile"
        return "/client"
    if role == "lawyer":
        if target == TargetType.REQUEST and target_id:
            return f"/lawyer/requests/{target_id}"
        if target == TargetType.CASE and target_id:
            return f"/lawyer/cases/{target_id}"
        if target in (TargetType.VERIFICATION, TargetType.PROFILE):
            return "/lawyer/profile"
        return "/lawyer"
    return "/"


@dataclass(frozen=True)
class Page:
    items: list[Notification]
    next_before: uuid.UUID | None


def list_notifications(
    db: Session,
    user_id: uuid.UUID,
    *,
    unread_only: bool = False,
    limit: int = LIST_DEFAULT_LIMIT,
    before: uuid.UUID | None = None,
) -> Page:
    """The user's notifications, newest first. ``before`` is the id of the last
    one already shown (the cursor is its (created_at, id))."""
    stmt = select(Notification).where(Notification.user_id == user_id)
    if unread_only:
        stmt = stmt.where(Notification.read_at.is_(None))
    if before is not None:
        cursor = db.execute(
            select(Notification.created_at, Notification.id).where(
                Notification.id == before, Notification.user_id == user_id
            )
        ).first()
        if cursor is None:
            raise UnknownCursorError(str(before))
        stmt = stmt.where(
            tuple_(Notification.created_at, Notification.id)
            < tuple_(cursor.created_at, cursor.id)
        )
    rows = list(
        db.scalars(
            stmt.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(
                limit + 1
            )
        )
    )
    more = len(rows) > limit
    items = rows[:limit]
    return Page(items=items, next_before=items[-1].id if more else None)


def unread_count(db: Session, user_id: uuid.UUID) -> int:
    return db.scalar(
        select(func.count())
        .select_from(Notification)
        .where(Notification.user_id == user_id, Notification.read_at.is_(None))
    )


def mark_read(
    db: Session, user_id: uuid.UUID, notification_id: uuid.UUID
) -> Notification | None:
    """Mark one of the user's notifications read; None if it isn't theirs.
    Already read: unchanged (the first read time is kept)."""
    notification = db.scalar(
        select(Notification).where(
            Notification.id == notification_id, Notification.user_id == user_id
        )
    )
    if notification is not None and notification.read_at is None:
        notification.read_at = datetime.now(UTC)
    return notification


def mark_all_read(db: Session, user_id: uuid.UUID) -> int:
    """Mark every unread notification of the user read; how many changed."""
    result = db.execute(
        update(Notification)
        .where(Notification.user_id == user_id, Notification.read_at.is_(None))
        .values(read_at=datetime.now(UTC))
    )
    return result.rowcount
