"""FastAPI router for authentication endpoints."""

import logging

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.security import HTTPAuthorizationCredentials
from services.email import EmailSender
from services.legal.consent import missing_account_consents
from sqlalchemy.orm import Session

from app.auth import account_email
from app.auth.account_email import (
    EmailRateLimiter,
    get_email_rate_limiter,
    get_email_sender,
)
from app.auth.dependencies import bearer_scheme, get_current_user
from app.auth.email import normalize_email
from app.auth.rate_limit import RateLimiter, get_login_rate_limiter
from app.auth.schemas import (
    EmailOnlyRequest,
    MeResponse,
    MessageResponse,
    ResetPasswordRequest,
    TokenResponse,
    UserLogin,
    UserRegister,
    UserResponse,
    VerifyEmailRequest,
)
from app.auth.security import (
    create_access_token,
    decode_access_token,
    revoke_token,
)
from app.auth.service import authenticate_user, register_user
from app.core.config import Settings, get_settings
from app.db.models import User
from app.db.session import get_db

logger = logging.getLogger(__name__)

router = APIRouter()

# SCRUM-562: one answer whether or not the email has an account.
EMAIL_ACCEPTED = MessageResponse(
    message_ar=(
        "إذا كان هذا البريد مسجلاً لدينا فستصلك رسالة خلال دقائق. "
        "تحقق من صندوق الوارد ومجلد الرسائل غير المرغوب فيها."
    ),
    message="If this email has an account, a message is on its way.",
)
INVALID_EMAIL_TOKEN = {
    "code": "invalid_or_expired_token",
    "message_ar": "الرابط غير صالح أو منتهي الصلاحية. اطلب رابطاً جديداً.",
}
EMAIL_RATE_LIMIT_MESSAGE_AR = (
    "طلبت عدداً كبيراً من الرسائل خلال وقت قصير. حاول مرة أخرى لاحقاً."
)
TOKEN_RATE_LIMIT_MESSAGE_AR = "محاولات كثيرة خلال وقت قصير. حاول مرة أخرى لاحقاً."


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _raise_if_limited(retry_after: int | None, message_ar: str) -> None:
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "rate_limited",
                "message_ar": message_ar,
                "retryable": True,
            },
            headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
        )


def _enforce_email_rate_limit(
    limiter: EmailRateLimiter, request: Request, email: str
) -> None:
    _raise_if_limited(
        limiter.check(email=email, ip=_client_ip(request)),
        EMAIL_RATE_LIMIT_MESSAGE_AR,
    )


def _enforce_token_rate_limit(
    request: Request, limiter: EmailRateLimiter = Depends(get_email_rate_limiter)
) -> None:
    """Per-IP limit on the endpoints that take an emailed token."""
    _raise_if_limited(
        limiter.check_token_attempt(ip=_client_ip(request)),
        TOKEN_RATE_LIMIT_MESSAGE_AR,
    )


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    response_model=UserResponse,
)
def register(
    payload: UserRegister,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    sender: EmailSender = Depends(get_email_sender),
    settings: Settings = Depends(get_settings),
) -> UserResponse:
    """Register a new client or lawyer user and email a verification link."""
    user = register_user(db, payload)
    response = UserResponse.model_validate(user)
    try:
        account_email.send_verification(db, user, background, sender, settings)
    except Exception as exc:
        # The account exists; the user can ask for a new link.
        db.rollback()
        logger.warning("Could not issue a verification email: %s", type(exc).__name__)
    return response


@router.post(
    "/login",
    response_model=TokenResponse,
)
def login(
    payload: UserLogin,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    limiter: RateLimiter = Depends(get_login_rate_limiter),
) -> TokenResponse:
    """Authenticate with email and password and receive a bearer access token."""
    ip_key = f"ip:{request.client.host if request.client else 'unknown'}"
    email_key = f"email:{normalize_email(payload.email, allow_special_use=True)}"
    decision = limiter.reserve_attempt(ip_key, email_key)
    if decision.retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many login attempts. Try again later.",
            headers={
                "Retry-After": str(decision.retry_after),
                "Cache-Control": "no-store",
            },
        )

    reservation = decision.reservation
    if reservation is None:
        raise RuntimeError("rate limiter returned neither a reservation nor a block")

    completed_successfully = False
    try:
        user = authenticate_user(db, payload)
        settings = get_settings()
        access_token = create_access_token(
            subject=str(user.id), password_changed_at=user.password_changed_at
        )
        response.headers["Cache-Control"] = "no-store"
        token_response = TokenResponse(
            access_token=access_token,
            token_type="bearer",
            expires_in=settings.access_token_expire_minutes * 60,
        )
        completed_successfully = True
        return token_response
    finally:
        if completed_successfully:
            limiter.complete_success(reservation)
        else:
            limiter.complete_failure(reservation)


@router.get(
    "/me",
    response_model=MeResponse,
)
def get_me(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MeResponse:
    """The signed-in user, and which consents (terms, privacy) are still needed."""
    user = UserResponse.model_validate(current_user)
    return MeResponse(
        **user.model_dump(exclude={"email_verified"}),
        email_verified_at=user.email_verified_at,  # excluded from dumps
        consent_required=missing_account_consents(db, current_user.id),
    )


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    _current_user: User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> None:
    """Revoke the current bearer access token's JTI until expiration (SCRUM-569)."""
    if credentials is not None and credentials.credentials:
        payload = decode_access_token(credentials.credentials)
        jti = payload.get("jti")
        exp = payload.get("exp")
        if jti:
            revoke_token(str(jti), exp=float(exp) if exp is not None else None)


# --- email verification and password reset (SCRUM-562) ----------------------


@router.post(
    "/verify-email",
    response_model=MessageResponse,
    dependencies=[Depends(_enforce_token_rate_limit)],
)
def verify_email(
    payload: VerifyEmailRequest,
    response: Response,
    db: Session = Depends(get_db),
) -> MessageResponse:
    """Consume an emailed verification token and mark the email verified."""
    response.headers["Cache-Control"] = "no-store"
    if account_email.verify_email(db, payload.token) is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=INVALID_EMAIL_TOKEN)
    return MessageResponse(
        message_ar="تم تأكيد بريدك الإلكتروني بنجاح.",
        message="Your email address is verified.",
    )


@router.post(
    "/resend-verification",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=MessageResponse,
)
def resend_verification(
    payload: EmailOnlyRequest,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    sender: EmailSender = Depends(get_email_sender),
    settings: Settings = Depends(get_settings),
    limiter: EmailRateLimiter = Depends(get_email_rate_limiter),
) -> MessageResponse:
    """Email a new verification link. Same answer whether or not the email
    has an account (or is already verified)."""
    _enforce_email_rate_limit(limiter, request, payload.email)
    account_email.request_verification_resend(
        db, payload.email, background, sender, settings
    )
    return EMAIL_ACCEPTED


@router.post(
    "/forgot-password",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=MessageResponse,
)
def forgot_password(
    payload: EmailOnlyRequest,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    sender: EmailSender = Depends(get_email_sender),
    settings: Settings = Depends(get_settings),
    limiter: EmailRateLimiter = Depends(get_email_rate_limiter),
) -> MessageResponse:
    """Email a password reset link. Same answer whether or not the email has
    an account; the email itself is sent after the response."""
    _enforce_email_rate_limit(limiter, request, payload.email)
    account_email.request_password_reset(
        db, payload.email, background, sender, settings
    )
    return EMAIL_ACCEPTED


@router.post(
    "/reset-password",
    response_model=MessageResponse,
    dependencies=[Depends(_enforce_token_rate_limit)],
)
def reset_password(
    payload: ResetPasswordRequest,
    response: Response,
    db: Session = Depends(get_db),
) -> MessageResponse:
    """Set a new password with an emailed reset token. Every existing access
    token of the user stops working."""
    response.headers["Cache-Control"] = "no-store"
    user = account_email.reset_password(db, payload.token, payload.new_password)
    if user is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=INVALID_EMAIL_TOKEN)
    return MessageResponse(
        message_ar="تم تغيير كلمة المرور. سجّل الدخول بكلمة المرور الجديدة.",
        message="Your password has been changed. Sign in with the new password.",
    )
