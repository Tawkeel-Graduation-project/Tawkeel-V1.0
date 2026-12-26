"""The readiness endpoint and what it shares with the admin one (SCRUM-444).

``GET /admin/health/ready`` runs the checks and says which part failed.
``GET /health/ready`` is public: it never runs one, it only repeats whether the
last result in this process was ready (``app.core.readiness``).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Response

from app.client.router import get_chat_embedder, get_chat_provider
from app.core.config import get_settings
from app.core.readiness import (
    Probes,
    Readiness,
    ReadinessDetails,
    ReadinessResponse,
    embeddings_settings,
    quick_settings,
)
from app.db.session import probe_session

router = APIRouter()
readiness = Readiness()


def get_readiness_probes() -> Probes:
    """The chat's own embedder and model, with short timeouts. Built inside the
    check, which reports an error as failed (overridable in tests)."""
    settings = get_settings()
    return (
        lambda: get_chat_embedder(embeddings_settings(settings)),
        lambda: get_chat_provider(quick_settings(settings)),
    )


async def readiness_result(
    response: Response, probes: Annotated[Probes, Depends(get_readiness_probes)]
) -> ReadinessDetails:
    """Run the checks, or reuse a recent result, and set the 503. For the admin
    endpoint only: this calls the models."""
    result = await readiness.check(probe_session, *probes)
    if result.status != "ready":
        response.status_code = 503
    return result


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    responses={503: {"model": ReadinessResponse}},
)
async def readiness_check(response: Response) -> ReadinessResponse:
    """The last result of ``GET /admin/health/ready``: 200 if the assistant could
    answer then, 503 if not or if no check has run yet. Never starts a check."""
    last = readiness.last
    if last is None or last.status != "ready":
        response.status_code = 503
    if last is None:
        return ReadinessResponse(status="not_ready")
    return ReadinessResponse(status=last.status, checked_at=last.checked_at)
