"""Guest session start endpoint with CAPTCHA and abuse limits (SCRUM-491, 555)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from services.security.captcha import (
    CaptchaVerificationError,
    CaptchaVerifier,
    TurnstileVerifier,
)

from app.auth.guest_abuse import (
    GuestAbuseLimiter,
    get_guest_abuse_limiter,
    issue_guest_token,
)
from app.core.config import Settings, get_settings

router = APIRouter()


class GuestSessionStartRequest(BaseModel):
    device_id: str = Field(min_length=8, max_length=128)
    captcha_token: str | None = Field(default=None, max_length=4096)


class GuestSessionStartResponse(BaseModel):
    guest_token: str
    expires_in: int
    token_type: str = "bearer"


def get_captcha_verifier(
    settings: Settings = Depends(get_settings),
) -> CaptchaVerifier | None:
    if not settings.turnstile_enabled:
        return None
    if settings.turnstile_secret_key is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="CAPTCHA verification is not configured",
        )
    return TurnstileVerifier(
        secret_key=settings.turnstile_secret_key.get_secret_value(),
        verify_url=settings.turnstile_verify_url,
        expected_hostname=settings.turnstile_expected_hostname,
    )


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.post(
    "/session",
    response_model=GuestSessionStartResponse,
    status_code=status.HTTP_201_CREATED,
)
def start_guest_session(
    payload: GuestSessionStartRequest,
    request: Request,
    limiter: GuestAbuseLimiter = Depends(get_guest_abuse_limiter),
    verifier: CaptchaVerifier | None = Depends(get_captcha_verifier),
) -> GuestSessionStartResponse:
    """Start an anonymous guest session after rate-limit and CAPTCHA checks."""
    ip = _client_ip(request)
    retry_after = limiter.check_session_start(ip=ip, device_id=payload.device_id)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "rate_limited",
                "message_ar": ("محاولات كثيرة لبدء جلسة زائر. حاول مرة أخرى بعد قليل."),
                "retryable": True,
            },
            headers={"Retry-After": str(retry_after)},
        )

    if verifier is not None:
        try:
            verifier.verify(payload.captcha_token or "", remote_ip=ip)
        except CaptchaVerificationError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "captcha_failed",
                    "message_ar": (
                        "تعذّر التحقق من أنك لست برنامجاً آلياً. حاول مرة أخرى."
                    ),
                    "retryable": True,
                },
            ) from exc

    token, ttl = issue_guest_token(device_id=payload.device_id, ip=ip)
    return GuestSessionStartResponse(guest_token=token, expires_in=ttl)
