"""Free-question quota hook for guests (SCRUM-538 -> SCRUM-490).

SCRUM-490 (free-question quota and credits ledger) plugs in here. Both guest
chat endpoints (``POST /guest/chat`` and ``/guest/chat/stream``) call this
after the session, rate-limit and notice checks and BEFORE the question is
saved or any model is called. Raise an ``HTTPException`` (for example 402 or
429 with ``{"code", "message_ar", "retryable"}``) to refuse the question.
"""

from __future__ import annotations

from fastapi import Depends
from sqlalchemy.orm import Session

from app.db.models import GuestSession
from app.db.session import get_db
from app.guest.dependencies import require_guest_notice


def enforce_guest_question_quota(
    session: GuestSession = Depends(require_guest_notice),
    db: Session = Depends(get_db),
) -> GuestSession:
    """No quota yet: every question is allowed (SCRUM-490 replaces this)."""
    return session
