"""A lawyer's weekly availability and time off (SCRUM-378).

Storage and validation only; booking is ``services.meetings.service``. The caller
holds the lawyer's profile, so no meeting is booked while hours or time off change.
Weekly slots are local Africa/Cairo wall-clock times (see ``slots``); blocks
are absolute instants stored as naive UTC, like every other timestamp column.

Nothing here commits: the caller commits once.
"""

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, exists, select
from sqlalchemy.orm import Session

from app.db.models import AvailabilityBlock, AvailabilitySlot, LawyerProfile, Meeting
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.availability.slots import WeeklySlot, check_slots

BLOCK_MAX_AHEAD = timedelta(days=365)
BLOCK_REASON_MAX = 200


class BlockValidationError(ValueError):
    """A block is not acceptable (HTTP 422)."""


class BlockNotFoundError(LookupError):
    """No such block (HTTP 404)."""


class BlockForbiddenError(PermissionError):
    """The block belongs to another lawyer (HTTP 403)."""


class BlockOverlapsMeetingError(Exception):
    """A booked meeting is in this time off (HTTP 409)."""


def weekly_slots(db: Session, lawyer_id: uuid.UUID) -> list[AvailabilitySlot]:
    return list(
        db.scalars(
            select(AvailabilitySlot)
            .where(AvailabilitySlot.lawyer_id == lawyer_id)
            .order_by(AvailabilitySlot.weekday, AvailabilitySlot.start_time)
        )
    )


def blocks(db: Session, lawyer_id: uuid.UUID) -> list[AvailabilityBlock]:
    return list(
        db.scalars(
            select(AvailabilityBlock)
            .where(AvailabilityBlock.lawyer_id == lawyer_id)
            .order_by(AvailabilityBlock.starts_at, AvailabilityBlock.id)
        )
    )


def weekly_slots_by_lawyer(
    db: Session, lawyer_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[WeeklySlot]]:
    """Weekly slots of many lawyers in one query (no blocks, no reasons)."""
    ids = list(lawyer_ids)
    found: dict[uuid.UUID, list[WeeklySlot]] = defaultdict(list)
    if not ids:
        return found
    rows = db.scalars(
        select(AvailabilitySlot)
        .where(AvailabilitySlot.lawyer_id.in_(ids))
        .order_by(AvailabilitySlot.weekday, AvailabilitySlot.start_time)
    )
    for row in rows:
        found[row.lawyer_id].append(
            WeeklySlot(row.weekday, row.start_time, row.end_time)
        )
    return found


def upcoming_blocks_by_lawyer(
    db: Session, lawyer_ids: Iterable[uuid.UUID], now: datetime
) -> dict[uuid.UUID, list[tuple[datetime, datetime]]]:
    """Time off that has not ended yet, as aware UTC (start, end), for many
    lawyers in one query. No reasons: only the instants (SCRUM-352)."""
    ids = list(lawyer_ids)
    found: dict[uuid.UUID, list[tuple[datetime, datetime]]] = defaultdict(list)
    if not ids:
        return found
    cutoff = now.astimezone(UTC).replace(tzinfo=None)
    rows = db.execute(
        select(
            AvailabilityBlock.lawyer_id,
            AvailabilityBlock.starts_at,
            AvailabilityBlock.ends_at,
        )
        .where(AvailabilityBlock.lawyer_id.in_(ids), AvailabilityBlock.ends_at > cutoff)
        .order_by(AvailabilityBlock.starts_at)
    )
    for lawyer_id, starts_at, ends_at in rows:
        found[lawyer_id].append(
            (starts_at.replace(tzinfo=UTC), ends_at.replace(tzinfo=UTC))
        )
    return found


def replace_slots(
    db: Session,
    profile: LawyerProfile,
    slots: Sequence[WeeklySlot],
    *,
    actor_id: uuid.UUID,
) -> list[AvailabilitySlot]:
    """Replace the lawyer's whole weekly set. Validates first
    (SlotValidationError), so an invalid set changes nothing."""
    ordered = check_slots(slots)
    db.execute(delete(AvailabilitySlot).where(AvailabilitySlot.lawyer_id == profile.id))
    rows = [
        AvailabilitySlot(
            lawyer_id=profile.id, weekday=s.weekday, start_time=s.start, end_time=s.end
        )
        for s in ordered
    ]
    db.add_all(rows)
    db.flush()
    # Counts only: availability is the lawyer's, the audit trail needs no values.
    log_event(
        db,
        actor_id=actor_id,
        action=AuditAction.AVAILABILITY_UPDATED,
        after={"slot_count": len(rows)},
    )
    return rows


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise BlockValidationError("start_at and end_at need a timezone offset")
    return value.astimezone(UTC).replace(tzinfo=None)


def add_block(
    db: Session,
    profile: LawyerProfile,
    start_at: datetime,
    end_at: datetime,
    reason: str | None,
    *,
    actor_id: uuid.UUID,
    now: datetime | None = None,
) -> AvailabilityBlock:
    """Time off between two timezone-aware instants (stored as naive UTC)."""
    starts, ends = _naive_utc(start_at), _naive_utc(end_at)
    if ends <= starts:
        raise BlockValidationError("end_at must be after start_at")
    now = (now or datetime.now(UTC)).astimezone(UTC).replace(tzinfo=None)
    if ends > now + BLOCK_MAX_AHEAD:
        raise BlockValidationError("Blocks can be at most one year ahead")
    reason = (reason or "").strip() or None
    if reason is not None and (len(reason) > BLOCK_REASON_MAX or "\x00" in reason):
        raise BlockValidationError(f"reason is at most {BLOCK_REASON_MAX} characters")
    if db.scalar(
        select(
            exists().where(
                Meeting.lawyer_id == profile.id,
                Meeting.status == "booked",
                Meeting.starts_at < ends,
                Meeting.ends_at > max(starts, now),  # one that is over may stay
            )
        )
    ):
        raise BlockOverlapsMeetingError
    block = AvailabilityBlock(
        lawyer_id=profile.id, starts_at=starts, ends_at=ends, reason=reason
    )
    db.add(block)
    db.flush()
    log_event(
        db,
        actor_id=actor_id,
        action=AuditAction.AVAILABILITY_UPDATED,
        after={"block_count": len(blocks(db, profile.id))},
    )
    return block


def delete_block(
    db: Session, profile: LawyerProfile, block_id: uuid.UUID, *, actor_id: uuid.UUID
) -> None:
    block = db.get(AvailabilityBlock, block_id)
    if block is None:
        raise BlockNotFoundError("Block not found")
    if block.lawyer_id != profile.id:
        raise BlockForbiddenError("Not your block")
    db.delete(block)
    db.flush()
    log_event(
        db,
        actor_id=actor_id,
        action=AuditAction.AVAILABILITY_UPDATED,
        after={"block_count": len(blocks(db, profile.id))},
    )
