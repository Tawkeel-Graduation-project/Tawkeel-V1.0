"""Admin: list lawyers and verify them (SCRUM-350), so a new lawyer can be
shown to clients without editing the database."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from services.lawyers.profile import (
    ADMIN_LIST_DEFAULT_LIMIT,
    ADMIN_LIST_MAX_LIMIT,
    IncompleteProfileError,
    ProfileNotFoundError,
    list_profiles,
    set_verified,
)
from sqlalchemy.orm import Session

from app.admin.schemas import AdminLawyerResponse
from app.auth.dependencies import require_admin
from app.db.models import LawyerProfile, User
from app.db.session import get_db

router = APIRouter(dependencies=[Depends(require_admin)])


def _response(profile: LawyerProfile, user: User) -> AdminLawyerResponse:
    return AdminLawyerResponse.of(
        profile, user, email=user.email, created_at=user.created_at
    )


@router.get("/lawyers", response_model=list[AdminLawyerResponse])
def list_lawyers(
    verified: bool | None = None,
    limit: int = Query(default=ADMIN_LIST_DEFAULT_LIMIT, ge=1, le=ADMIN_LIST_MAX_LIMIT),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> list[AdminLawyerResponse]:
    """Lawyers, newest registration first; ``verified`` filters (omit for all)."""
    rows = list_profiles(db, verified=verified, limit=limit, offset=offset)
    return [_response(profile, user) for profile, user in rows]


def _set_verified(
    db: Session, profile_id: uuid.UUID, verified: bool, admin: User
) -> AdminLawyerResponse:
    try:
        profile, user = set_verified(db, profile_id, verified, actor_id=admin.id)
    except ProfileNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except IncompleteProfileError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    db.commit()
    return _response(profile, user)


@router.post("/lawyers/{profile_id}/verify", response_model=AdminLawyerResponse)
def verify_lawyer(
    profile_id: uuid.UUID,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> AdminLawyerResponse:
    """Show the lawyer to clients. 409 if full_name, niches or city is missing;
    already verified: 200, nothing written."""
    return _set_verified(db, profile_id, True, admin)


@router.post("/lawyers/{profile_id}/unverify", response_model=AdminLawyerResponse)
def unverify_lawyer(
    profile_id: uuid.UUID,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> AdminLawyerResponse:
    """Hide the lawyer from clients and block new requests. Existing requests
    and cases are unchanged."""
    return _set_verified(db, profile_id, False, admin)
