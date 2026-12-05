"""``require_consent``: the app can't be used without the current terms and
privacy consents (SCRUM-558)."""

from fastapi import Depends, HTTPException, status
from services.legal.consent import missing_account_consents
from services.legal.registry import current_versions
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.db.models import User
from app.db.session import get_db

CONSENT_REQUIRED = "consent_required"


def require_consent(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> User:
    """403 ``consent_required`` until the user accepted the current versions.

    Admins are exempt: they run the platform rather than use it as a client
    or lawyer, and the admin screens don't exist yet.
    """
    if current_user.role == "admin":
        return current_user
    missing = missing_account_consents(db, current_user.id)
    if missing:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": CONSENT_REQUIRED,
                "missing": missing,
                "versions": current_versions(missing),
            },
        )
    return current_user
