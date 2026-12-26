"""Account settings (SCRUM-565, story SCRUM-500): GET/PATCH /me/account and
POST /me/password. Consent history (/me/consents) and "delete my data"
(/me/delete-data) are elsewhere; the account response links to them.

GET /me/account and POST /me/password work without the current consents (you
can always see your data and secure your account); PATCH needs them.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials
from services.accounts.service import set_password, update_account
from services.lawyers.profile import VerificationLockedError
from sqlalchemy.orm import Session

from app.account.router import _revoke
from app.account.schemas import (
    AccountResponse,
    ChangePasswordRequest,
    UpdateAccountRequest,
)
from app.auth.dependencies import bearer_scheme, get_current_user
from app.auth.email import normalize_email
from app.auth.rate_limit import RateLimiter, get_login_rate_limiter
from app.auth.refresh_tokens import start_family
from app.auth.schemas import TokenResponse
from app.auth.security import verify_password
from app.auth.service import token_response
from app.core.config import get_settings
from app.db.models import User
from app.db.session import get_db
from app.legal.dependencies import require_consent

router = APIRouter()


@router.get("/account", response_model=AccountResponse)
def get_my_account(current_user: User = Depends(get_current_user)) -> AccountResponse:
    """The signed-in user's account (client, lawyer or admin)."""
    return AccountResponse.model_validate(current_user)


@router.patch(
    "/account",
    response_model=AccountResponse,
    dependencies=[Depends(require_consent)],
    responses={409: {"description": "A lawyer's name while verification is open"}},
)
def update_my_account(
    payload: UpdateAccountRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AccountResponse:
    """Change ``full_name`` and/or ``phone``; returns the whole account."""
    try:
        update_account(db, current_user, payload.model_dump(exclude_unset=True))
    except VerificationLockedError as exc:
        db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "verification_locked",
                "fields": ["full_name"],
                "message": str(exc),
            },
        ) from exc
    db.commit()
    db.refresh(current_user)
    return AccountResponse.model_validate(current_user)


@router.post(
    "/password",
    response_model=TokenResponse,
    responses={
        403: {"description": "Wrong current password"},
        422: {"description": "Weak new password, or the same as the current one"},
        429: {"description": "Too many wrong passwords (shared with login)"},
    },
)
def change_my_password(
    payload: ChangePasswordRequest,
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
    limiter: RateLimiter = Depends(get_login_rate_limiter),
) -> TokenResponse:
    """Change the password. Every existing token of the user stops working,
    in every worker; the response carries a new access and refresh token for
    this session."""
    response.headers["Cache-Control"] = "no-store"
    ip_key = f"ip:{request.client.host if request.client else 'unknown'}"
    # Same keys as login: wrong passwords here and at login count together.
    email_key = f"email:{normalize_email(current_user.email, allow_special_use=True)}"
    decision = limiter.reserve_attempt(ip_key, email_key)
    if decision.retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": "rate_limited", "message": "Too many attempts."},
            headers={"Retry-After": str(decision.retry_after)},
        )
    valid, _ = verify_password(payload.current_password, current_user.password_hash)
    if not valid:
        limiter.complete_failure(decision.reservation)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "wrong_password", "message": "Wrong password"},
        )
    limiter.complete_success(decision.reservation)
    if verify_password(payload.new_password, current_user.password_hash)[0]:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "same_password",
                "message": "The new password must differ from the current one",
            },
        )

    settings = get_settings()
    set_password(db, current_user, payload.new_password)
    issued = start_family(db, current_user, settings)
    if issued is None:  # the account was deleted meanwhile
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    tokens = token_response(issued, settings)
    db.commit()
    _revoke(credentials)
    return tokens
