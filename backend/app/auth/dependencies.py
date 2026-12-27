"""FastAPI authentication dependencies."""

import uuid

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import decode_access_token, password_stamp
from app.db.models import RefreshToken, User
from app.db.session import get_db

# auto_error=False allows returning uniform 401 across missing,
# malformed, or expired tokens
bearer_scheme = HTTPBearer(auto_error=False)


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    """Validate access token and return the current active User.

    Returns a uniform 401 with WWW-Authenticate: Bearer for missing, malformed,
    expired, invalid, or deleted user tokens, for tokens issued before the
    user's last password change, and for tokens of a session that was ended
    (logout, or a refresh token used twice).
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    if credentials is None or not credentials.credentials:
        raise credentials_exception

    try:
        payload = decode_access_token(credentials.credentials)
        subject: str | None = payload.get("sub")
        if subject is None:
            raise credentials_exception
        user_id = uuid.UUID(subject)
        # Absent from access tokens issued before SCRUM-567.
        sid = payload.get("sid")
        family_id = uuid.UUID(sid) if sid is not None else None
    except (jwt.PyJWTError, ValueError, TypeError):
        raise credentials_exception

    user = db.scalar(select(User).where(User.id == user_id))
    # A deleted or system user's tokens can never authenticate (SCRUM-560/483).
    if user is None or user.deleted_at is not None or user.role == "system":
        raise credentials_exception
    # Issued before the last password change: revoked in every worker (SCRUM-565).
    if payload.get("pwc") != password_stamp(user.password_changed_at):
        raise credentials_exception
    # The session was ended by a logout or by refresh-token reuse, possibly in
    # another worker (SCRUM-567). Its rows outlive its access tokens: see
    # refresh_tokens.start_family.
    if family_id is not None and db.scalar(
        select(RefreshToken.id)
        .where(
            RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_not(None)
        )
        .limit(1)
    ):
        raise credentials_exception

    return user


def require_role(*allowed_roles: str):
    """Dependency factory enforcing that the authenticated user has an authorized role.

    Raises:
        HTTPException(403): If the authenticated user's role is not in allowed_roles.
        HTTPException(401): If credentials are missing, invalid, or expired.
    """

    def role_verifier(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Forbidden: role '{current_user.role}' is not authorized "
                    "for this resource"
                ),
            )
        return current_user

    return role_verifier


require_client = require_role("client")
require_lawyer = require_role("lawyer")
require_admin = require_role("admin")
