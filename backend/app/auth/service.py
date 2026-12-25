"""Authentication service layer for user registration and authentication."""

from fastapi import HTTPException, status
from services.legal.consent import record_consent
from services.legal.registry import (
    ACCOUNT_DOCS,
    CURRENT,
    PRIVACY,
    TERMS,
    current_versions,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.email import normalize_email
from app.auth.refresh_tokens import IssuedRefreshToken
from app.auth.schemas import TokenResponse, UserLogin, UserRegister
from app.auth.security import (
    create_access_token,
    hash_password,
    verify_dummy_password,
    verify_password,
)
from app.core.config import Settings
from app.db.models import LawyerProfile, User


def register_user(db: Session, data: UserRegister) -> User:
    """Register a new user.

    Catches unique constraints to handle duplicate email race conditions.
    """
    seen = {TERMS: data.terms_version, PRIVACY: data.privacy_version}
    if any(seen[doc] != CURRENT[doc] for doc in ACCOUNT_DOCS):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "stale_version",
                "versions": current_versions(ACCOUNT_DOCS),
            },
        )
    email = normalize_email(str(data.email))
    existing_user = db.scalar(select(User).where(User.email == email))
    if existing_user is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A user with this email already exists",
        )

    user = User(
        email=email,
        full_name=data.full_name,
        role=data.role,
        password_hash=hash_password(data.password),
    )
    db.add(user)
    try:
        db.flush()
        if user.role == "lawyer":
            # Same transaction: a lawyer never exists without a profile. It
            # stays unverified (hidden from clients) until an admin checks it.
            db.add(LawyerProfile(user_id=user.id, verified=False))
        # SCRUM-558: the user and both consents are written together or not at all.
        for doc in ACCOUNT_DOCS:
            record_consent(db, user.id, doc, seen[doc])
        db.commit()
        db.refresh(user)
        return user
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A user with this email already exists",
        ) from exc


def authenticate_user(db: Session, data: UserLogin) -> User:
    """Authenticate a user by email and password.

    Equalizes timing on non-existent users and persists password rehash when required.
    """
    email = normalize_email(data.email, allow_special_use=True)
    user = db.scalar(select(User).where(User.email == email))
    if user is None or user.deleted_at is not None:  # tombstone (SCRUM-560)
        verify_dummy_password(data.password)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    is_valid, needs_rehash = verify_password(data.password, user.password_hash)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if needs_rehash:
        user.password_hash = hash_password(data.password)
        db.add(user)
        db.commit()
        db.refresh(user)

    return user


def token_response(issued: IssuedRefreshToken, settings: Settings) -> TokenResponse:
    """The access and refresh tokens of one session, as returned to the client."""
    return TokenResponse(
        access_token=create_access_token(
            subject=str(issued.user.id),
            password_changed_at=issued.user.password_changed_at,
            session_id=issued.family_id,
        ),
        expires_in=settings.access_token_expire_minutes * 60,
        refresh_token=issued.raw_token,
        refresh_expires_in=issued.expires_in,
    )
