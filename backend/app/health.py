"""The readiness endpoint and what it shares with the admin one (SCRUM-444).

``GET /health/ready`` is public and says only ready or not. Which part failed is
in ``GET /admin/health/ready``. Both read one cached result per process
(``app.core.readiness``), so calling them often makes no outside calls.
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
)
from app.db.session import probe_session

router = APIRouter()
readiness = Readiness()


def get_readiness_probes() -> Probes:
    """The chat's own embedder and model, with short timeouts and no retries, so
    a dead one can't keep worker threads busy. Built inside the check, which
    reports an error as failed (overridable in tests)."""
    quick = get_settings().model_copy(
        update={
            "llm_timeout_seconds": 5.0,
            "openai_timeout_seconds": 5.0,
            "openai_total_deadline_seconds": 5.0,
            "llm_max_attempts": 1,
        }
    )
    return lambda: get_chat_embedder(quick), lambda: get_chat_provider(quick)


async def readiness_result(
    response: Response, probes: Annotated[Probes, Depends(get_readiness_probes)]
) -> ReadinessDetails:
    """Dependency of both endpoints; also sets the 503."""
    result = await readiness.check(probe_session, *probes)
    if result.status != "ready":
        response.status_code = 503
    return result


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    responses={503: {"model": ReadinessResponse}},
)
async def readiness_check(
    result: Annotated[ReadinessDetails, Depends(readiness_result)],
) -> ReadinessResponse:
    """200 when the assistant can answer, 503 when it can't."""
    return ReadinessResponse(status=result.status)
