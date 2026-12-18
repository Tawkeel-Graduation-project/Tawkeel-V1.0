"""GET /credits and GET /credits/ledger (SCRUM-542): the signed-in user's own
balance and ledger. Consent required; any role."""

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from services.credits.service import (
    LEDGER_DEFAULT_LIMIT,
    LEDGER_MAX_LIMIT,
    Policy,
    Subject,
    UnknownCursorError,
    balance_of,
    is_unlimited,
    list_ledger,
    resets_at,
)
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.core.timestamps import UTCDateTime
from app.db.models import User
from app.db.session import get_db

router = APIRouter()


class CreditsResponse(BaseModel):
    balance: int | None  # null when unlimited
    monthly_allowance: int | None
    resets_at: UTCDateTime | None  # the next monthly top-up
    unlimited: bool


class LedgerItem(BaseModel):
    id: uuid.UUID
    delta: int
    reason: str
    balance_after: int
    ref_type: str | None
    ref_id: uuid.UUID | None
    note: str | None  # an admin's note on an admin_grant
    created_at: UTCDateTime


class LedgerPage(BaseModel):
    items: list[LedgerItem]
    next_before: uuid.UUID | None


@router.get("", response_model=CreditsResponse)
def get_my_credits(
    db: Session = Depends(get_db), current_user: User = Depends(get_current_user)
) -> CreditsResponse:
    """Free questions left. Admins and lawyers are unlimited."""
    if is_unlimited(current_user):
        return CreditsResponse(
            balance=None, monthly_allowance=None, resets_at=None, unlimited=True
        )
    subject, now = Subject.user(current_user.id), datetime.now(UTC)
    policy = Policy.from_settings()
    return CreditsResponse(
        balance=balance_of(db, subject, now=now, policy=policy),
        monthly_allowance=policy.monthly,
        resets_at=resets_at(subject, now),
        unlimited=False,
    )


@router.get("/ledger", response_model=LedgerPage)
def get_my_ledger(
    limit: int = Query(default=LEDGER_DEFAULT_LIMIT, ge=1, le=LEDGER_MAX_LIMIT),
    before: uuid.UUID | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> LedgerPage:
    """Every change of the balance, newest first. ``before``: the id of the
    last row shown (``next_before`` of the previous page); 422 if it isn't
    one of the user's rows."""
    try:
        rows, next_before = list_ledger(db, current_user.id, limit=limit, before=before)
    except UnknownCursorError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Unknown cursor"
        ) from exc
    return LedgerPage(
        items=[LedgerItem.model_validate(r, from_attributes=True) for r in rows],
        next_before=next_before,
    )
