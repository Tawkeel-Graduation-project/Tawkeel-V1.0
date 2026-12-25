"""Delete idle and expired guest sessions (SCRUM-541).

Run by ``scripts.cleanup_guests`` from a cron job (every 15 minutes; see
docs/integration-plan.md). A session is due when a grace margin has
passed since ``expires_at``, or since ``last_active_at`` reached the idle
limit, so a request that started just before either limit can finish before its
session is deleted. The database's ``now()`` decides, not the clock of the
container the job runs in. No lock is held while a request runs: that would
keep a transaction open for a whole streamed answer (about 30 s), so the grace
margin (at least one minute) covers it instead.

Each batch locks its sessions with ``FOR UPDATE SKIP LOCKED``, deletes them one
by one through ``delete_guest_session_data`` (conversations, messages and
redaction mappings go; usage rows are kept unlinked) and commits. Two runs at
once never take the same session: each skips the rows the other holds.

Only counts and the duration are logged: never tokens, ids or text.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.db.models import Conversation, GuestSession, Message, RedactionPlaceholder
from services.guest.deletion import delete_guest_session_data

logger = logging.getLogger(__name__)


@dataclass
class CleanupResult:
    """Totals for one run. In a dry run: what would be deleted."""

    sessions: int = 0
    conversations: int = 0
    messages: int = 0
    redaction_mappings: int = 0
    usage_rows_unlinked: int = 0
    batches: int = 0
    dry_run: bool = False


def due_condition(idle: timedelta, grace: timedelta):
    """Sessions past their absolute expiry or their idle limit by the grace
    margin, by the database's clock."""
    now = func.now()
    return or_(
        GuestSession.expires_at <= now - grace,
        GuestSession.last_active_at < now - idle - grace,
    )


def _preview(db: Session, condition) -> CleanupResult:
    sessions = select(GuestSession.id).where(condition)
    conversations = select(Conversation.id).where(
        Conversation.guest_session_id.in_(sessions)
    )

    def count(statement) -> int:
        return db.scalar(select(func.count()).select_from(statement.subquery()))

    return CleanupResult(
        sessions=count(sessions),
        conversations=count(conversations),
        messages=count(
            select(Message.id).where(Message.conversation_id.in_(conversations))
        ),
        redaction_mappings=count(
            select(RedactionPlaceholder.id).where(
                RedactionPlaceholder.scope_type == "conversation",
                RedactionPlaceholder.scope_id.in_(conversations),
            )
        ),
        dry_run=True,
    )


def cleanup_guest_sessions(
    db: Session,
    *,
    idle: timedelta,
    grace: timedelta,
    batch_size: int,
    dry_run: bool = False,
) -> CleanupResult:
    """Delete every due guest session, ``batch_size`` per transaction.

    ``dry_run`` only counts what would be deleted and changes nothing.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    condition = due_condition(idle, grace)
    if dry_run:
        result = _preview(db, condition)
        db.rollback()
        return result

    result = CleanupResult()
    while True:
        session_ids = db.scalars(
            select(GuestSession.id)
            .where(condition)
            .order_by(GuestSession.last_active_at)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        ).all()
        if not session_ids:
            db.rollback()
            break
        for session_id in session_ids:
            counts = delete_guest_session_data(session_id, db)
            result.sessions += counts["guest_sessions"]
            result.conversations += counts["conversations"]
            result.messages += counts["messages"]
            result.redaction_mappings += counts["redaction_placeholders"]
            result.usage_rows_unlinked += counts["llm_usage_unlinked"]
        db.commit()
        result.batches += 1
        if len(session_ids) < batch_size:
            break
    return result


def log_summary(result: CleanupResult, duration_seconds: float) -> None:
    """One line of counts and the duration (no ids, tokens or text)."""
    fields = " ".join(f"{key}={value}" for key, value in asdict(result).items())
    logger.info(
        "Guest cleanup %s: %s duration_ms=%d",
        "dry run" if result.dry_run else "done",
        fields,
        round(duration_seconds * 1000),
    )
