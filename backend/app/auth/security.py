"""Cryptographic security utilities for password hashing and JWT management."""

import time
import uuid
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import JWT_ALGORITHM, get_settings

_hasher = PasswordHasher()
# Pre-computed dummy hash using standard Argon2 parameters for timing equalization
DUMMY_ARGON2_HASH = _hasher.hash("dummy_mitigation_password_for_timing")


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2 with default library parameters."""
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> tuple[bool, bool]:
    """Verify a plaintext password against an Argon2 hash.

    Returns:
        tuple[bool, bool]: (is_valid, needs_rehash)
    """
    try:
        if _hasher.verify(password_hash, password):
            needs_rehash = _hasher.check_needs_rehash(password_hash)
            return True, needs_rehash
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return False, False
    except Exception:
        return False, False
    return False, False


def verify_dummy_password(password: str) -> None:
    """Run password verification against a dummy hash to equalize timing.

    Used when a user is not found in the database.
    """
    verify_password(password, DUMMY_ARGON2_HASH)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def password_stamp(changed_at: datetime | None) -> int | None:
    """The ``pwc`` claim: when the user's password last changed, in whole
    microseconds since the epoch, or None if it never changed (SCRUM-565).

    get_current_user refuses a token whose claim isn't the user's current
    stamp, so a password change ends every older token in every worker. Exact
    microseconds, not ``iat`` (whole seconds), so a token issued in the same
    second as the change is still told apart.
    """
    if changed_at is None:
        return None
    if changed_at.tzinfo is None:
        changed_at = changed_at.replace(tzinfo=timezone.utc)
    return (changed_at - _EPOCH) // timedelta(microseconds=1)


def create_access_token(
    subject: str,
    expires_delta: timedelta | None = None,
    now: datetime | None = None,
    *,
    password_changed_at: datetime | None = None,
    session_id: uuid.UUID | None = None,
) -> str:
    """Create a signed JWT access token.

    Claims:
        - sub: Subject identifier (typically User UUID string)
        - iat: Issued at (UTC timestamp)
        - exp: Expiration (UTC timestamp)
        - jti: Unique token identifier (UUID4 string)
        - pwc: ``password_stamp(password_changed_at)``, only once the password
          has been changed
        - sid: the refresh-token family (SCRUM-567), so logout can end it
    """
    settings = get_settings()
    current_time = now if now is not None else datetime.now(timezone.utc)
    if expires_delta is not None:
        expire_time = current_time + expires_delta
    else:
        expire_time = current_time + timedelta(
            minutes=settings.access_token_expire_minutes
        )

    payload = {
        "sub": subject,
        "iat": int(current_time.timestamp()),
        "exp": int(expire_time.timestamp()),
        "jti": str(uuid.uuid4()),
    }
    stamp = password_stamp(password_changed_at)
    if stamp is not None:
        payload["pwc"] = stamp
    if session_id is not None:
        payload["sid"] = str(session_id)

    return jwt.encode(
        payload,
        settings.jwt_secret_key.get_secret_value(),
        algorithm=JWT_ALGORITHM,
    )


def decode_access_token(
    token: str,
    secret_key: str | None = None,
) -> dict[str, Any]:
    """Decode and validate a JWT access token.

    Pins algorithm to HS256 and requires sub, exp, and iat claims.
    Raises jwt.PyJWTError if the token is invalid, expired, or malformed.
    """
    settings = get_settings()
    secret = (
        secret_key
        if secret_key is not None
        else settings.jwt_secret_key.get_secret_value()
    )

    payload = jwt.decode(
        token,
        secret,
        algorithms=[JWT_ALGORITHM],
        options={"require": ["exp", "sub", "iat"]},
    )
    jti = payload.get("jti")
    if jti and is_token_revoked(str(jti)):
        raise jwt.InvalidTokenError("Token has been revoked")
    return payload


class TokenRevocationStore:
    """Bounded in-memory JTI revocation registry (SCRUM-569).

    Stored in process memory, so revocations apply per worker process and are
    cleared on restart (sufficient for a single-worker deployment; move to shared
    storage such as Redis or PostgreSQL before running multiple workers).
    """

    def __init__(self, *, max_entries: int = 10_000) -> None:
        self._revoked: dict[str, float] = {}
        self._max_entries = max_entries
        self._lock = Lock()

    def revoke(self, jti: str, *, exp: float | None = None) -> None:
        now = time.time()
        expiry = exp if exp is not None else now + 86400
        with self._lock:
            self._purge_expired(now)
            if len(self._revoked) >= self._max_entries:
                oldest = min(self._revoked, key=lambda k: self._revoked[k])
                self._revoked.pop(oldest, None)
            self._revoked[jti] = expiry

    def is_revoked(self, jti: str) -> bool:
        now = time.time()
        with self._lock:
            self._purge_expired(now)
            return jti in self._revoked

    def _purge_expired(self, now: float) -> None:
        expired = [k for k, v in self._revoked.items() if v <= now]
        for k in expired:
            self._revoked.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._revoked.clear()


_revocation_store = TokenRevocationStore()


def revoke_token(jti: str, *, exp: float | None = None) -> None:
    """Revoke a token JTI until its expiration timestamp."""
    _revocation_store.revoke(jti, exp=exp)


def is_token_revoked(jti: str) -> bool:
    """Return True if ``jti`` has been revoked."""
    return _revocation_store.is_revoked(jti)


def clear_revoked_tokens() -> None:
    """Clear the in-memory revocation registry (intended for test cleanup)."""
    _revocation_store.clear()
