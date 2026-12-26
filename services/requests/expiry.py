"""Expire requests no lawyer answered in time (SCRUM-575).

Run by ``python -m scripts.expire_requests``. Idempotent and safe to run often,
also twice at once. A lawyer may still accept an overdue request until this job
has changed its status.

Each request gets its own transaction, so one failure never undoes or stops
the others. Lock order: the job holds the request, then its notification needs
the users' rows, while ``services.security.deletion`` locks them the other way
round. ``LOCK_TIMEOUT`` is shorter than PostgreSQL's 1 s deadlock check, so in
that cycle the job gives up, not the user deleting their data; the request
stays ``sent`` and the next run takes it.
"""

import logging
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import DateTime, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.db.models import Request
from services.audit.timeline import SYSTEM_ACTOR_ID
from services.requests.service import transition_request
from services.requests.states import RequestStatus

logger = logging.getLogger(__name__)

LOCK_TIMEOUT = "500ms"
# serialization_failure, deadlock_detected, lock_not_available
RETRYABLE_SQLSTATES = frozenset({"40001", "40P01", "55P03"})


@dataclass
class ExpiryResult:
    expired: int = 0
    retry_later: int = 0  # a row was busy; the next run takes it
    failed: int = 0
    first_error: Exception | None = None  # of the failed ones; for error tracking


def expire_requests(
    db: Session, *, after: timedelta, dry_run: bool = False
) -> ExpiryResult:
    """Move every request ``sent`` at least ``after`` ago to ``expired``, by the
    database's clock. Commits (or rolls back) per request; logs counts and
    error types only. ``dry_run`` only counts them."""
    # created_at is naive UTC.
    utc_now = func.timezone("UTC", func.now(), type_=DateTime())
    overdue = (
        Request.status == RequestStatus.SENT.value,
        Request.created_at <= utc_now - after,
    )
    ids = db.scalars(
        select(Request.id).where(*overdue).order_by(Request.created_at, Request.id)
    ).all()
    db.rollback()  # read only: don't keep a transaction open
    result = ExpiryResult()
    if dry_run:
        result.expired = len(ids)
        return result

    for request_id in ids:
        try:
            db.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            # Skipped if someone is answering or cancelling it right now, or did.
            request = db.scalar(
                select(Request)
                .where(Request.id == request_id, *overdue)
                .with_for_update(skip_locked=True)
            )
            if request is not None:
                transition_request(db, request, RequestStatus.EXPIRED, SYSTEM_ACTOR_ID)
            db.commit()
            result.expired += request is not None
        except Exception as exc:
            db.rollback()
            sqlstate = (
                getattr(exc.orig, "sqlstate", None)
                if isinstance(exc, DBAPIError)
                else None
            )
            if sqlstate in RETRYABLE_SQLSTATES:
                result.retry_later += 1
                logger.warning(
                    "A request was busy (%s); left as sent for the next run", sqlstate
                )
            else:
                result.failed += 1
                result.first_error = result.first_error or exc
                logger.error(
                    "Could not expire a request (%s); left as sent", type(exc).__name__
                )
    return result
