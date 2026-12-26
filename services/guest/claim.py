"""Move a guest's chats into the account they signed up for or logged into
(SCRUM-544).

One transaction: lock the guest session, point its conversations at the user
with a single UPDATE, mark the session claimed (its token stops working) and
write the audit event. Conversation ids don't change, so messages and redaction
mappings (keyed by conversation id) stay valid without being touched.

Lock order, the same everywhere so nothing deadlocks: user, guest session,
conversations (see ``services.guest.deletion`` and
``services.security.deletion``).

``llm_usage`` rows are not moved: they record who spent the tokens at the time.
Moving them would charge guest questions to the user's daily limit, and could
block the intake they signed up for. The monthly budget counts them either way.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.db.models import Conversation, GuestSession, User
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.guest.sessions import hash_value, is_active, is_token


def claim_guest_session(
    db: Session, raw_token: str, *, user_id: uuid.UUID, idle: timedelta
) -> list[uuid.UUID] | None:
    """Move the session's conversations to ``user_id`` and end the session.

    Runs in the caller's transaction (the caller commits). Returns the ids of
    the conversations moved, or None if the token is unknown, expired, idle or
    already claimed by someone else; the caller must then roll back, because the
    session row may be locked. The same user may repeat it, even after the
    session's time limits: it then moves only what is still in the session,
    normally nothing, because a new chat takes the same session lock and is
    refused once ``claimed_at`` is set
    (``services.guest.sessions.lock_open_session``).
    """
    if not is_token(raw_token):
        return None
    # KEY SHARE: waits for an account deletion, which locks the row FOR UPDATE.
    user = db.scalar(
        select(User.id)
        .where(User.id == user_id, User.deleted_at.is_(None))
        .with_for_update(read=True, key_share=True)
    )
    if user is None:
        return None
    session = db.scalar(
        select(GuestSession)
        .where(
            GuestSession.token_hash == hash_value(raw_token),
            # The time limits apply to a first claim only, not to a repeat.
            or_(GuestSession.claimed_by_user_id == user_id, is_active(idle)),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if session is None:
        return None
    first = session.claimed_at is None
    if not first and session.claimed_by_user_id != user_id:
        return None

    moved = list(
        db.scalars(
            update(Conversation)
            .where(Conversation.guest_session_id == session.id)
            .values(user_id=user_id, guest_session_id=None)
            .returning(Conversation.id)
        ).all()
    )
    if first:
        session.claimed_at = func.now()
        session.claimed_by_user_id = user_id
    if first or moved:
        log_event(
            db,
            actor_id=user_id,
            action=AuditAction.GUEST_SESSION_CLAIMED,
            after={
                "guest_session_id": str(session.id),
                "conversation_ids": sorted(str(c) for c in moved),
                "conversations_moved": len(moved),
            },
        )
    db.flush()
    return moved
