"""POST /me/delete-data: "delete my data" (SCRUM-560, story SCRUM-498).

Not behind the consent check: someone who never accepted the terms can still
delete their data. Password attempts are rate-limited like login.
"""

import uuid
from datetime import datetime
from typing import Literal

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from services.security.deletion import (
    DeletionRefusedError,
    delete_user_personal_data,
    purge_verification_files,
)
from services.security.verification_storage import EncryptedVerificationStore
from sqlalchemy.orm import Session

from app.auth.dependencies import bearer_scheme, get_current_user
from app.auth.email import normalize_email
from app.auth.rate_limit import RateLimiter, get_login_rate_limiter
from app.auth.security import decode_access_token, revoke_token, verify_password
from app.core.timestamps import UTCDateTime, utc_clock
from app.db.models import User
from app.db.session import get_db

router = APIRouter()


class DeleteDataRequest(BaseModel):
    password: str = Field(min_length=1, max_length=1024, repr=False)
    confirm: Literal["DELETE"]


class DeleteDataResponse(BaseModel):
    status: Literal["deleted"] = "deleted"
    deleted_at: UTCDateTime
    counts: dict[str, int]


def get_verification_store() -> EncryptedVerificationStore:
    return EncryptedVerificationStore()


def _revoke(credentials: HTTPAuthorizationCredentials | None) -> None:
    """Also drop this token from the in-process revocation list (the DB check
    in get_current_user is what stops every token, in every worker)."""
    try:
        claims = decode_access_token(credentials.credentials)
    except (AttributeError, jwt.PyJWTError):
        return
    if claims.get("jti"):
        revoke_token(str(claims["jti"]), exp=claims.get("exp"))


@router.post(
    "/delete-data",
    response_model=DeleteDataResponse,
    responses={
        403: {"description": "Wrong password"},
        409: {"description": "Admin account, or a lawyer with open cases"},
        429: {"description": "Too many wrong passwords"},
    },
)
def delete_my_data(
    payload: DeleteDataRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
    limiter: RateLimiter = Depends(get_login_rate_limiter),
    store: EncryptedVerificationStore = Depends(get_verification_store),
    now: datetime = Depends(utc_clock),
) -> DeleteDataResponse:
    """Delete the signed-in user's data and leave an anonymized tombstone.
    Every token of the user stops working; signing in is no longer possible."""
    user_id: uuid.UUID = current_user.id
    ip_key = f"ip:{request.client.host if request.client else 'unknown'}"
    # Same keys as login: wrong passwords here and at login count together.
    email_key = f"email:{normalize_email(current_user.email, allow_special_use=True)}"
    decision = limiter.reserve_attempt(ip_key, email_key)
    if decision.retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many attempts. Try again later.",
            headers={"Retry-After": str(decision.retry_after)},
        )
    valid, _ = verify_password(payload.password, current_user.password_hash)
    if not valid:
        limiter.complete_failure(decision.reservation)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Wrong password"
        )
    limiter.complete_success(decision.reservation)

    try:
        result = delete_user_personal_data(db, user_id=user_id, now=now)
    except DeletionRefusedError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    deleted_at: datetime = current_user.deleted_at
    db.commit()
    result.counts["verification_files"] = purge_verification_files(result, store)
    _revoke(credentials)
    return DeleteDataResponse(deleted_at=deleted_at, counts=result.counts)
