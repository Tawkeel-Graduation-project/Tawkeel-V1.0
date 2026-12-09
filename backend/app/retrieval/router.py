"""Authenticated API routes for legal chunk retrieval with tenant isolation."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.auth.ai_rate_limit import enforce_ai_rate_limit
from app.auth.dependencies import get_current_user
from app.auth.ownership import verify_case_ownership
from app.db.models import User
from app.db.session import get_db
from app.db.vector_store import search_legal_chunks
from app.retrieval.schemas import (
    RetrievalRequest,
    RetrievalResponse,
    RetrievedLegalChunk,
)

router = APIRouter()


@router.post(
    "/search",
    response_model=RetrievalResponse,
    dependencies=[Depends(enforce_ai_rate_limit)],
)
def retrieve_legal_chunks(
    payload: RetrievalRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> RetrievalResponse:
    """Search the shared legal corpus using a validated embedding.

    When ``case_id`` is provided, the endpoint first verifies that the
    authenticated user is authorized to access that case (SCRUM-275 tenant
    isolation). Unauthorized users receive a 403, ensuring cross-user
    retrieval returns nothing. The legal corpus itself is public and
    accessible to all authenticated users regardless of case_id.
    """
    # SCRUM-275: enforce tenant isolation when case context is provided
    if payload.case_id is not None:
        verify_case_ownership(db, payload.case_id, current_user)

    results = search_legal_chunks(db, payload.embedding, limit=payload.limit)
    return RetrievalResponse(
        results=[
            RetrievedLegalChunk(
                id=chunk.id,
                source_type=chunk.source_type,
                source_name=chunk.source_name,
                article_number=chunk.article_number,
                source_date=chunk.source_date,
                url=chunk.url,
                text=chunk.text,
                cosine_distance=distance,
            )
            for chunk, distance in results
        ]
    )
