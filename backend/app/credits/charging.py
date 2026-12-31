"""Charging one legal-chat question (SCRUM-542): ``QuestionCharge``.

Order in a chat route: auth -> consent -> AI rate limit -> budget check ->
``charge()`` -> the model -> ``settle()``. ``charge()`` commits before the
model is called (the account row is locked only for that moment) and
refuses with 402 ``credits_exhausted`` or 409 ``duplicate_request``.
``settle()`` keeps the credit only if the question got an answer; anything
else (a failure, an exception, a disconnect, a clarification question)
gives it back. If the server stops before ``settle()``, or settling fails,
the charge stays open and is given back later (``STALE_AFTER`` in
services.credits.service). Guest chat uses the same class with
``Subject.guest(...)`` (app.guest.quota); see docs/credits.md.
"""

import logging
import uuid
from datetime import datetime

from fastapi import Depends, Header, HTTPException, status
from services.credits.service import (
    CreditsExhaustedError,
    Subject,
    consume_credit,
    is_unlimited,
    keep_charge,
    refund_credit,
)
from services.rag.presenter import ReplyKind
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.core.timestamps import as_utc
from app.db.models import User
from app.db.session import get_db

logger = logging.getLogger(__name__)

# A question that got an answer (a saved answer too). "No reliable source" is
# an answer; a clarification question isn't (the client's follow-up is the
# charged question).
CHARGED_KINDS = frozenset({ReplyKind.ANSWERED, ReplyKind.NO_SOURCE})

EXHAUSTED_AR = {
    True: "انتهت أسئلتك المجانية كزائر. سجّل الدخول أو أنشئ حساباً لتحصل على المزيد.",
    False: "انتهت أسئلتك المجانية لهذا الشهر. يتجدد رصيدك في بداية الشهر القادم.",
}
DUPLICATE_AR = "تم استلام هذا السؤال من قبل. حدّث المحادثة لترى الرد."
INVALID_KEY_AR = "تعذّر إرسال السؤال. أعد المحاولة."


def _iso(value: datetime | None) -> str | None:
    """As every API timestamp (app.core.timestamps): UTC ending in "Z"."""
    if value is None:
        return None
    return as_utc(value).isoformat().replace("+00:00", "Z")


def exhausted(exc: CreditsExhaustedError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_402_PAYMENT_REQUIRED,
        detail={
            "code": "credits_exhausted",
            "message_ar": EXHAUSTED_AR[exc.login_required],
            "retryable": False,
            "login_required": exc.login_required,
            "resets_at": _iso(exc.resets_at),
        },
    )


def idempotency_key(
    key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> str:
    """The client's ``Idempotency-Key`` (a UUID, one per question), or a new
    one: without it a resent request is charged again."""
    if key is None:
        return str(uuid.uuid4())
    try:
        return str(uuid.UUID(key))
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "invalid_idempotency_key",
                "message_ar": INVALID_KEY_AR,
                "retryable": False,
            },
        ) from None


class QuestionCharge:
    """One question's credit. ``subject`` None: unlimited, nothing written."""

    def __init__(self, db: Session | None, subject: Subject | None, key: str) -> None:
        self.db, self.subject, self.key = db, subject, key
        self.balance: int | None = None
        self._attempt = ""  # this charge's own ledger key
        self._charged = self._settled = False

    def charge(self, ref_id: uuid.UUID | None = None) -> int | None:
        """Charge before the model is called; the balance left, or None when
        unlimited. 402 when none is left, 409 when this key was already
        charged (the replay is not answered again)."""
        if self.subject is None:
            return None
        try:
            result = consume_credit(
                self.db,
                self.subject,
                self.key,
                ref_type="conversation" if ref_id else None,
                ref_id=ref_id,
            )
        except CreditsExhaustedError as exc:
            self.db.commit()  # keeps a new account or this month's grant
            raise exhausted(exc) from exc
        self.db.commit()
        if result.replayed:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "duplicate_request",
                    "message_ar": DUPLICATE_AR,
                    "retryable": False,
                },
            )
        self._charged, self._attempt = True, result.key
        self.balance = result.balance
        return self.balance

    def settle(
        self, kind: str | None, conversation_id: uuid.UUID | None = None
    ) -> int | None:
        """After the question: keep the credit if ``kind`` is an answer, else
        give it back. Never raises; safe to call twice. The balance left."""
        if not self._charged or self._settled:
            return self.balance
        self._settled = True
        if kind in CHARGED_KINDS:
            try:
                again = keep_charge(
                    self.db, self.subject, self.key, attempt=self._attempt
                )
                self.db.commit()
            except Exception:  # left open: given back later, never charged twice
                self.db.rollback()
                logger.exception("Settling a credit failed")
                return self.balance
            if again is not None:
                self.balance = again
            return self.balance
        try:
            self.db.rollback()  # the question may have failed mid-transaction
            refunded = refund_credit(
                self.db,
                self.subject,
                self.key,
                ref_type="conversation" if conversation_id else None,
                ref_id=conversation_id,
                attempt=self._attempt,
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            logger.exception("Credit refund failed")
            return self.balance
        if refunded is not None:
            self.balance = refunded
        return self.balance


def get_question_charge(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    key: str = Depends(idempotency_key),
) -> QuestionCharge:
    """The signed-in user's charge for this question (overridable in tests)."""
    subject = None if is_unlimited(current_user) else Subject.user(current_user.id)
    return QuestionCharge(db, subject, key)
