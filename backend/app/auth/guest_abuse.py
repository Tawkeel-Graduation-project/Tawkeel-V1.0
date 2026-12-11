"""Per-IP and per-device guest rate limiting and signed guest tokens (SCRUM-491)."""

from __future__ import annotations

import math
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from functools import lru_cache
from threading import Lock
from typing import Any, Callable

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials

from app.auth.dependencies import bearer_scheme
from app.core.config import JWT_ALGORITHM, get_settings

GUEST_RATE_LIMIT_MESSAGE_AR = (
    "لقد أرسلت عدداً كبيراً من الطلبات خلال وقت قصير. حاول مرة أخرى بعد قليل."
)


@dataclass
class _WindowState:
    timestamps: deque[float] = field(default_factory=deque)


class GuestAbuseLimiter:
    """Thread-safe bounded sliding-window limiter keyed by IP and device ID."""

    def __init__(
        self,
        *,
        session_ip_limit: int = 10,
        session_device_limit: int = 5,
        ai_ip_limit: int = 30,
        ai_device_limit: int = 20,
        window_seconds: int = 900,
        max_tracked_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.session_ip_limit = session_ip_limit
        self.session_device_limit = session_device_limit
        self.ai_ip_limit = ai_ip_limit
        self.ai_device_limit = ai_device_limit
        self.window_seconds = window_seconds
        self.max_tracked_keys = max_tracked_keys
        self._clock = clock
        self._entries: OrderedDict[str, _WindowState] = OrderedDict()
        self._lock = Lock()

    def _check_and_record(self, key: str, limit: int, now: float) -> int | None:
        cutoff = now - self.window_seconds
        state = self._entries.get(key)
        if state is None:
            if len(self._entries) >= self.max_tracked_keys:
                self._entries.popitem(last=False)
            state = _WindowState()
            self._entries[key] = state
        else:
            self._entries.move_to_end(key)

        while state.timestamps and state.timestamps[0] <= cutoff:
            state.timestamps.popleft()

        if len(state.timestamps) >= limit:
            retry_after = max(
                1, math.ceil(state.timestamps[0] + self.window_seconds - now)
            )
            return retry_after

        state.timestamps.append(now)
        return None

    def check_session_start(self, *, ip: str, device_id: str) -> int | None:
        """Check and record a guest session start; returns Retry-After or None."""
        now = self._clock()
        with self._lock:
            ip_retry = self._check_and_record(f"gs:ip:{ip}", self.session_ip_limit, now)
            if ip_retry is not None:
                return ip_retry
            dev_retry = self._check_and_record(
                f"gs:dev:{device_id}", self.session_device_limit, now
            )
            return dev_retry

    def check_ai_call(self, *, ip: str, device_id: str) -> int | None:
        """Check and record a guest AI request; returns Retry-After or None."""
        now = self._clock()
        with self._lock:
            ip_retry = self._check_and_record(f"ai:ip:{ip}", self.ai_ip_limit, now)
            if ip_retry is not None:
                return ip_retry
            dev_retry = self._check_and_record(
                f"ai:dev:{device_id}", self.ai_device_limit, now
            )
            return dev_retry


@lru_cache
def get_guest_abuse_limiter() -> GuestAbuseLimiter:
    s = get_settings()
    return GuestAbuseLimiter(
        session_ip_limit=s.guest_session_ip_limit,
        session_device_limit=s.guest_session_device_limit,
        ai_ip_limit=s.guest_ai_ip_limit,
        ai_device_limit=s.guest_ai_device_limit,
        window_seconds=s.guest_rate_limit_window_seconds,
    )


def issue_guest_token(*, device_id: str, ip: str) -> tuple[str, int]:
    """Issue a signed short-lived JWT bound to the guest device."""
    s = get_settings()
    now = int(time.time())
    ttl = s.guest_session_ttl_seconds
    payload = {
        "sub": f"guest:{uuid.uuid4()}",
        "role": "guest",
        "device_id": device_id,
        "ip": ip,
        "iat": now,
        "exp": now + ttl,
    }
    token = jwt.encode(
        payload, s.jwt_secret_key.get_secret_value(), algorithm=JWT_ALGORITHM
    )
    return token, ttl


def decode_guest_token(token: str) -> dict[str, Any]:
    """Decode and validate a signed guest JWT."""
    s = get_settings()
    payload = jwt.decode(
        token,
        s.jwt_secret_key.get_secret_value(),
        algorithms=[JWT_ALGORITHM],
        options={"require": ["exp", "sub", "iat"]},
    )
    if payload.get("role") != "guest" or not payload.get("device_id"):
        raise jwt.InvalidTokenError("Not a valid guest token")
    return payload


def enforce_guest_ai_rate_limit(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    limiter: GuestAbuseLimiter = Depends(get_guest_abuse_limiter),
) -> dict[str, Any]:
    """Validate guest token and enforce per-IP and per-device AI rate limits.

    Dependency ready for guest AI endpoints once implemented (SCRUM-489/538).
    """
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate guest credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None or not credentials.credentials:
        raise unauthorized
    try:
        claims = decode_guest_token(credentials.credentials)
    except jwt.PyJWTError as exc:
        raise unauthorized from exc

    ip = request.client.host if request.client else "unknown"
    device_id = str(claims["device_id"])
    retry_after = limiter.check_ai_call(ip=ip, device_id=device_id)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "rate_limited",
                "message_ar": GUEST_RATE_LIMIT_MESSAGE_AR,
                "retryable": True,
            },
            headers={"Retry-After": str(retry_after)},
        )
    return claims
