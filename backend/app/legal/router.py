"""Legal texts (public) and the user's consents (SCRUM-558)."""

from fastapi import APIRouter, Depends, HTTPException, Response, status
from services.legal.consent import accepted_current, record_consent, user_consents
from services.legal.registry import (
    StaleVersionError,
    UnknownLegalTextError,
    get_text,
)
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.db.models import Consent, User
from app.db.session import get_db
from app.legal.schemas import (
    AcceptConsentRequest,
    ConsentResponse,
    LegalTextResponse,
)

legal_router = APIRouter()
consents_router = APIRouter()


def _text(doc: str, version: str | None) -> LegalTextResponse:
    try:
        found = get_text(doc, version)
    except UnknownLegalTextError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return LegalTextResponse(
        doc=found.doc, version=found.version, text=found.text, sha256=found.sha256
    )


@legal_router.get("/{doc}", response_model=LegalTextResponse)
def current_legal_text(doc: str) -> LegalTextResponse:
    """The current version of ``terms``, ``privacy``, ``share_summary`` or
    ``guest_notice``."""
    return _text(doc, None)


@legal_router.get("/{doc}/{version}", response_model=LegalTextResponse)
def legal_text_version(doc: str, version: str) -> LegalTextResponse:
    """A specific (possibly older) version, e.g. to show what a user accepted."""
    return _text(doc, version)


def _consent(consent: Consent) -> ConsentResponse:
    return ConsentResponse(
        id=consent.id,
        type=consent.type,
        version=consent.document_version,
        sha256=consent.document_sha256,
        accepted_at=consent.consented_at,
        request_id=consent.request_id,
    )


@consents_router.get("/consents", response_model=list[ConsentResponse])
def list_my_consents(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[ConsentResponse]:
    """Every consent the user gave, newest first."""
    return [_consent(c) for c in user_consents(db, current_user.id)]


@consents_router.post(
    "/consents",
    response_model=ConsentResponse,
    status_code=status.HTTP_201_CREATED,
)
def accept_consent(
    payload: AcceptConsentRequest,
    response: Response,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ConsentResponse:
    """Accept the current terms or privacy notice. 409 ``stale_version`` if
    ``version`` is not current; 200 with the existing record if already
    accepted."""
    try:
        existing = accepted_current(db, current_user.id, payload.type)
        if existing is not None and existing.document_version == payload.version:
            response.status_code = status.HTTP_200_OK
            return _consent(existing)
        consent = record_consent(db, current_user.id, payload.type, payload.version)
    except StaleVersionError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": "stale_version", "versions": exc.versions},
        ) from exc
    db.commit()
    return _consent(consent)
