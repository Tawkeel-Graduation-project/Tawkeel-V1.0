"""Per-user rate limiting for all AI endpoints (SCRUM-520)."""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from functools import lru_cache
from threading import Lock
from typing import Callable

from fastapi import Depends, HTTPException, status

from app.auth.dependencies import get_current_user
from app.auth.rate_limit import retry_after_seconds
from app.core.config import get_settings
from app.db.models import User

AI_RATE_LIMIT_MESSAGE_AR = (
    "لقد أرسلت عدداً كبيراً من الطلبات خلال وقت قصير. حاول مرة أخرى بعد دقيقة."
)


@dataclass
class _WindowState:
    timestamps: deque[float] = field(default_factory=deque)


class AIRateLimiter:
    """Thread-safe bounded sliding-window rate limiter for AI endpoints."""

    def __init__(
        self,
        *,
        max_requests: int = 30,
        window_seconds: int = 60,
        max_tracked_keys: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_tracked_keys = max_tracked_keys
        self._clock = clock
        self._entries: OrderedDict[str, _WindowState] = OrderedDict()
        self._lock = Lock()

    def check(self, key: str) -> int | None:
        """Record one request for ``key``; return Retry-After seconds if limited."""
        now = self._clock()
        cutoff = now - self.window_seconds
        with self._lock:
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

            if len(state.timestamps) >= self.max_requests:
                deadline = state.timestamps[0] + self.window_seconds
                return retry_after_seconds(deadline, now, self.window_seconds)

            state.timestamps.append(now)
            return None

    def retry_after(self, key: str) -> int | None:
        """Like ``check``, but records nothing."""
        now = self._clock()
        cutoff = now - self.window_seconds
        with self._lock:
            state = self._entries.get(key)
            recent = [t for t in state.timestamps if t > cutoff] if state else []
            if len(recent) < self.max_requests:
                return None
            deadline = recent[0] + self.window_seconds
            return retry_after_seconds(deadline, now, self.window_seconds)


@lru_cache
def get_ai_rate_limiter() -> AIRateLimiter:
    s = get_settings()
    return AIRateLimiter(
        max_requests=s.ai_rate_limit_max_requests,
        window_seconds=s.ai_rate_limit_window_seconds,
    )


def enforce_ai_rate_limit(
    current_user: User = Depends(get_current_user),
    limiter: AIRateLimiter = Depends(get_ai_rate_limiter),
) -> None:
    """FastAPI dependency enforcing per-user rate limits on every AI endpoint."""
    user_key = str(current_user.id or current_user.email)
    retry_after = limiter.check(f"ai:user:{user_key}")
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "rate_limited",
                "message_ar": AI_RATE_LIMIT_MESSAGE_AR,
                "retryable": True,
            },
            headers={"Retry-After": str(retry_after)},
        )
