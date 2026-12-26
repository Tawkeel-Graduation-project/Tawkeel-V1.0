"""Delete idle and expired guest sessions (SCRUM-541).

Run by ``scripts.cleanup_guests`` from a cron job (every 15 minutes; see
docs/integration-plan.md). A session is due when a grace margin has
passed since ``expires_at``, or since ``last_active_at`` reached the idle
limit, so a request that started just before either limit can finish before its
session is deleted. The database's ``now()`` decides, not the clock of the
container the job runs in. No lock is held while a request runs: that would
keep a transaction open for a whole streamed answer (about 30 s), so the grace
margin (at least five minutes) covers it instead.

Each session has its own transaction: lock it with ``FOR UPDATE SKIP LOCKED``,
delete it through ``delete_guest_session_data`` (conversations, messages and
redaction mappings go; usage rows are kept unlinked), commit. So few locks are
held, briefly, and a deadlock or serialization failure undoes one session only:
it is logged and left for the next run. Two runs at once never take the same
session: each skips the rows the other holds.

Then a sweep deletes redaction mappings whose conversation no longer exists.
The redaction store commits them on its own connection with no foreign key, so
an answer still in progress can store one after its conversation was deleted.

Only counts, error types and the duration are logged: never tokens, ids or text.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import timedelta

from sqlalchemy import DateTime, and_, delete, func, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.db.models import Conversation, GuestSession, Message, RedactionPlaceholder
from services.guest.deletion import delete_guest_session_data

logger = logging.getLogger(__name__)

# serialization_failure, deadlock_detected: PostgreSQL chose to cancel this
# transaction because of another one; the same work can succeed later.
RETRYABLE_SQLSTATES = {"40001", "40P01"}


@dataclass
class CleanupResult:
    """Totals for one run. In a dry run: what would be deleted."""

    sessions: int = 0
    conversations: int = 0
    messages: int = 0
    redaction_mappings: int = 0
    usage_rows_unlinked: int = 0
    orphan_mappings: int = 0  # their conversation was already gone
    failed: int = 0  # left for the next run (deadlock or serialization)
    dry_run: bool = False


def due_condition(idle: timedelta, grace: timedelta):
    """Sessions past their absolute expiry or their idle limit by the grace
    margin, by the database's clock."""
    now = func.now()
    return or_(
        GuestSession.expires_at <= now - grace,
        GuestSession.last_active_at < now - idle - grace,
    )


def orphan_condition(grace: timedelta):
    """Conversation mappings older than the grace margin whose conversation does
    not exist. The margin keeps a mapping stored just before its conversation
    becomes visible.

    ``created_at`` has no time zone and holds UTC (``app.db.session``), so it is
    compared with the database's ``now()`` in UTC, whatever zone this
    connection uses.
    """
    now_utc = func.timezone("UTC", func.now(), type_=DateTime())
    return and_(
        RedactionPlaceholder.scope_type == "conversation",
        RedactionPlaceholder.created_at < now_utc - grace,
        ~select(Conversation.id)
        .where(Conversation.id == RedactionPlaceholder.scope_id)
        .exists(),
    )


def _preview(db: Session, condition, orphans) -> CleanupResult:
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
        orphan_mappings=count(select(RedactionPlaceholder.id).where(orphans)),
        dry_run=True,
    )


def _delete_if_due(db: Session, session_id: uuid.UUID, condition) -> dict | None:
    """Delete one session in its own transaction. None if another run holds it
    or it is no longer due."""
    locked = db.scalar(
        select(GuestSession.id)
        .where(GuestSession.id == session_id, condition)
        .with_for_update(skip_locked=True)
    )
    if locked is None:
        db.rollback()
        return None
    counts = delete_guest_session_data(session_id, db)
    db.commit()
    return counts


def _sweep_orphans(db: Session, orphans, batch_size: int) -> int:
    """Delete orphan mappings, ``batch_size`` per transaction."""
    total = 0
    while True:
        ids = db.scalars(
            select(RedactionPlaceholder.id)
            .where(orphans)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        ).all()
        if not ids:
            db.rollback()
            return total
        total += db.execute(
            delete(RedactionPlaceholder)
            .where(RedactionPlaceholder.id.in_(ids))
            .execution_options(synchronize_session=False)
        ).rowcount
        db.commit()


def cleanup_guest_sessions(
    db: Session,
    *,
    idle: timedelta,
    grace: timedelta,
    batch_size: int,
    dry_run: bool = False,
) -> CleanupResult:
    """Delete every due guest session, one transaction each, then the redaction
    mappings left without a conversation.

    ``batch_size`` is how many due sessions are looked up at a time, and how many
    orphan mappings are deleted per transaction. ``dry_run`` only counts what
    would be deleted and changes nothing.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    condition = due_condition(idle, grace)
    orphans = orphan_condition(grace)
    if dry_run:
        result = _preview(db, condition, orphans)
        db.rollback()
        return result

    result = CleanupResult()
    left: set[uuid.UUID] = set()  # still there: not looked up again in this run
    while True:
        session_ids = db.scalars(
            select(GuestSession.id)
            .where(condition, GuestSession.id.not_in(left))
            .order_by(GuestSession.last_active_at)
            .limit(batch_size)
        ).all()
        db.rollback()  # end the read before the first delete
        if not session_ids:
            break
        for session_id in session_ids:
            try:
                counts = _delete_if_due(db, session_id, condition)
            except DBAPIError as exc:
                db.rollback()
                if getattr(exc.orig, "sqlstate", None) not in RETRYABLE_SQLSTATES:
                    raise
                # Only the error type: the message can hold row values.
                logger.warning(
                    "Guest cleanup skipped a session: %s", type(exc.orig).__name__
                )
                result.failed += 1
                counts = None
            if counts is None:
                left.add(session_id)
                continue
            result.sessions += counts["guest_sessions"]
            result.conversations += counts["conversations"]
            result.messages += counts["messages"]
            result.redaction_mappings += counts["redaction_placeholders"]
            result.usage_rows_unlinked += counts["llm_usage_unlinked"]
    result.orphan_mappings = _sweep_orphans(db, orphans, batch_size)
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
