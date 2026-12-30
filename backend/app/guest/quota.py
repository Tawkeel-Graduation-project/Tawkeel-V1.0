"""The guest's free-question quota (SCRUM-542, story SCRUM-490).

Both guest chat endpoints (``POST /guest/chat`` and ``/guest/chat/stream``)
depend on this after the session, rate-limit and notice checks. The route then
charges after its budget check and BEFORE the question is saved or any model is
called: 402 ``credits_exhausted`` with ``login_required: true`` when the
session's ``CREDITS_GUEST_GRANT`` questions are used up. See docs/credits.md.
"""

from __future__ import annotations

from fastapi import Depends
from services.credits.service import Subject
from sqlalchemy.orm import Session

from app.credits.charging import QuestionCharge, idempotency_key
from app.db.models import GuestSession
from app.db.session import get_db
from app.guest.dependencies import require_guest_notice


def get_guest_question_charge(
    session: GuestSession = Depends(require_guest_notice),
    db: Session = Depends(get_db),
    key: str = Depends(idempotency_key),
) -> QuestionCharge:
    """This session's charge for one question, not charged yet. The subject is
    the id ``llm_usage.guest_session_id`` stores too."""
    return QuestionCharge(db, Subject.guest(str(session.id)), key)
