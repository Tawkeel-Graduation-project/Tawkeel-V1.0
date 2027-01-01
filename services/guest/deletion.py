"""Delete one guest session and everything tied to it (SCRUM-538, for SCRUM-541).

SCRUM-541's idle-session job calls ``delete_guest_session_data`` for each
session past ``GUEST_SESSION_IDLE_MINUTES`` or ``expires_at``.

- ``conversations`` and ``messages`` go with the session through the
  ``ON DELETE CASCADE`` foreign keys.
- ``redaction_placeholders`` point at conversations without a foreign key,
  so they are deleted here: once before the session, and once after it for a
  mapping an answer still in progress stored in between (the redaction store
  commits on its own connection). One stored even later is removed by the
  cleanup job's orphan sweep (``services.guest.cleanup``).
- ``llm_usage`` rows are kept but unlinked (``guest_session_id`` set to
  NULL), like a deleted user's rows (SCRUM-560 policy: anonymize). They hold
  no text, only token counts and cost, and the monthly team budget is summed
  from them: deleting them would let a month's spend look lower than it was.
- The ``credit_accounts`` row is kept but unlinked the same way (SCRUM-542):
  its ``credit_ledger`` rows are append-only and hold no text.
"""

from __future__ import annotations

import uuid

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.db.models import (
    Conversation,
    CreditAccount,
    GuestSession,
    LlmUsage,
    Message,
    RedactionPlaceholder,
)


def delete_guest_session_data(session_id: uuid.UUID, db: Session) -> dict[str, int]:
    """Delete the session, its chats and their redaction mappings, and unlink
    its usage rows and credit account. Runs in the caller's transaction (the
    caller commits). Returns how many rows each step touched."""
    # The session row first, then its conversations: the same order as
    # ``services.guest.claim`` (SCRUM-544), so the two never deadlock. A chat
    # being moved to an account is either moved first and left alone here, or
    # the claim waits for this transaction and then finds no session.
    db.execute(
        select(GuestSession.id).where(GuestSession.id == session_id).with_for_update()
    )
    conversations = db.scalars(
        select(Conversation.id)
        .where(Conversation.guest_session_id == session_id)
        .order_by(Conversation.id)
        .with_for_update()
    ).all()
    delete_mappings = delete(RedactionPlaceholder).where(
        RedactionPlaceholder.scope_type == "conversation",
        RedactionPlaceholder.scope_id.in_(conversations),
    )
    counts: dict[str, int] = {"conversations": len(conversations)}

    def run(key: str, statement) -> None:
        counts[key] = db.execute(statement).rowcount or 0

    run("redaction_placeholders", delete_mappings)
    run(
        "llm_usage_unlinked",
        update(LlmUsage)
        .where(LlmUsage.guest_session_id == str(session_id))
        .values(guest_session_id=None),
    )
    run(
        "credit_accounts_unlinked",
        update(CreditAccount)
        .where(CreditAccount.guest_session_id == str(session_id))
        .values(guest_session_id=None),
    )
    # Counted here because the CASCADE below deletes them (SCRUM-541 logs it).
    counts["messages"] = db.scalar(
        select(func.count())
        .select_from(Message)
        .where(Message.conversation_id.in_(conversations))
    )
    # CASCADE removes the conversations and their messages.
    run("guest_sessions", delete(GuestSession).where(GuestSession.id == session_id))
    counts["redaction_placeholders"] += db.execute(delete_mappings).rowcount or 0
    db.expire_all()
    return counts
