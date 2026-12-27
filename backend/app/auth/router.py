"""FastAPI router for authentication endpoints."""

import logging
import uuid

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

from app.auth import account_email, refresh_tokens
from app.auth.account_email import (
    EmailRateLimiter,
    get_email_rate_limiter,
    get_email_sender,
)
from app.auth.ai_rate_limit import AIRateLimiter
from app.auth.dependencies import bearer_scheme, get_current_user
from app.auth.email import normalize_email
from app.auth.rate_limit import RateLimiter, get_login_rate_limiter
from app.auth.refresh_tokens import (
    get_refresh_failure_limiter,
    get_refresh_family_limiter,
)
from app.auth.schemas import (
    EmailOnlyRequest,
    MeResponse,
    MessageResponse,
    RefreshRequest,
    ResetPasswordRequest,
    TokenResponse,
    UserLogin,
    UserRegister,
    UserResponse,
    VerifyEmailRequest,
)
from app.auth.security import decode_access_token, revoke_token
from app.auth.service import authenticate_user, register_user, token_response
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
# SCRUM-567: the same for an unknown, expired, used, revoked or tampered token.
INVALID_REFRESH_TOKEN = {
    "code": "invalid_refresh_token",
    "message_ar": "انتهت جلستك. يرجى تسجيل الدخول مرة أخرى.",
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
    """Authenticate with email and password and receive a short-lived bearer
    access token and a refresh token."""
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
        issued = refresh_tokens.start_family(db, user, settings)
        if issued is None:  # deleted or password changed since the check above
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password",
                headers={"WWW-Authenticate": "Bearer"},
            )
        tokens = token_response(issued, settings)
        db.commit()
        response.headers["Cache-Control"] = "no-store"
        completed_successfully = True
        return tokens
    finally:
        if completed_successfully:
            limiter.complete_success(reservation)
        else:
            limiter.complete_failure(reservation)


@router.post(
    "/refresh",
    response_model=TokenResponse,
    responses={
        401: {"description": "Unknown, expired, used or revoked refresh token"},
        429: {
            "description": "Too many refused from this IP, or too many in this session"
        },
    },
)
def refresh(
    payload: RefreshRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    failures: AIRateLimiter = Depends(get_refresh_failure_limiter),
    family_limiter: AIRateLimiter = Depends(get_refresh_family_limiter),
) -> TokenResponse:
    """Exchange a refresh token for a new access token and a new refresh token.
    The old one stops working; presenting it again ends the whole session."""
    ip_key = f"refresh-ip:{_client_ip(request)}"
    _raise_if_limited(failures.retry_after(ip_key), TOKEN_RATE_LIMIT_MESSAGE_AR)
    try:
        issued = refresh_tokens.rotate(
            db, payload.refresh_token, settings, family_limiter=family_limiter
        )
    except refresh_tokens.RefreshRateLimitedError as exc:
        _raise_if_limited(exc.retry_after, TOKEN_RATE_LIMIT_MESSAGE_AR)
        raise
    if issued is None:
        failures.check(ip_key)  # only refused refreshes count against the IP
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INVALID_REFRESH_TOKEN,
            headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
        )
    response.headers["Cache-Control"] = "no-store"
    return token_response(issued, settings)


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
    current_user: User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> None:
    """End this session: revoke its refresh tokens (SCRUM-567) and the bearer
    access token's JTI until expiration (SCRUM-569)."""
    if credentials is not None and credentials.credentials:
        payload = decode_access_token(credentials.credentials)
        jti = payload.get("jti")
        exp = payload.get("exp")
        if jti:
            revoke_token(str(jti), exp=float(exp) if exp is not None else None)
        # Absent from access tokens issued before SCRUM-567.
        sid = payload.get("sid")
        if sid:
            refresh_tokens.lock_user(db, current_user.id)
            refresh_tokens.revoke_family(db, current_user.id, uuid.UUID(sid))
            db.commit()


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
