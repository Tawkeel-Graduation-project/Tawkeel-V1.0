"""Per-IP and per-device guest rate limiting (SCRUM-491).

The guest credential itself lives in ``services.guest.sessions`` (SCRUM-538):
an opaque token stored as a hash, replacing the signed guest JWT that shared
``JWT_SECRET_KEY`` with user tokens.
"""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from functools import lru_cache
from threading import Lock
from typing import Callable

from app.auth.ai_rate_limit import AIRateLimiter
from app.auth.rate_limit import retry_after_seconds
from app.core.config import get_settings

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
            deadline = state.timestamps[0] + self.window_seconds
            return retry_after_seconds(deadline, now, self.window_seconds)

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


@lru_cache(maxsize=1)
def get_claim_failure_limiter() -> AIRateLimiter:
    """Failed ``POST /guest/claim`` requests per signed-in user (SCRUM-544), not
    per IP: users behind one proxy don't share a budget. Claims that work never
    count."""
    s = get_settings()
    return AIRateLimiter(
        max_requests=s.guest_claim_user_max_failures,
        window_seconds=s.guest_rate_limit_window_seconds,
    )
