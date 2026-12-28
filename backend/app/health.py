"""The readiness endpoint and what it shares with the admin one (SCRUM-444).

A background task runs the checks (``keep_readiness_fresh``), so the answer needs
no admin and no login. ``GET /admin/health/ready`` runs them on demand and says which
part failed. ``GET /health/ready`` is public: it never runs one, it only repeats
whether the last result in this process was ready (``app.core.readiness``).
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from app.client.router import get_chat_embedder, get_chat_provider
from app.core.config import get_settings
from app.core.readiness import (
    REFRESH_SECONDS,
    Probes,
    Readiness,
    ReadinessDetails,
    ReadinessResponse,
    embeddings_settings,
    quick_settings,
)
from app.db.session import dispose_probe_engine, get_db, probe_session

logger = logging.getLogger(__name__)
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


async def _refresh_forever() -> None:
    """One run at a time: ``check`` holds a lock, each part has a time limit, and
    the next run starts only after this one."""
    while True:
        try:
            await readiness.check(probe_session, *get_readiness_probes())
        except Exception as exc:  # keep going; the result gets too old meanwhile
            logger.error("Readiness: the check did not run: %s", type(exc).__name__)
        await asyncio.sleep(REFRESH_SECONDS)


@asynccontextmanager
async def keep_readiness_fresh() -> AsyncIterator[None]:
    """Check now and then every ``REFRESH_SECONDS`` while the app runs."""
    task = asyncio.create_task(_refresh_forever())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def close_readiness() -> None:
    """Free what the checks hold, at shutdown."""
    readiness.close()
    dispose_probe_engine()


async def readiness_result(
    response: Response,
    probes: Annotated[Probes, Depends(get_readiness_probes)],
    db: Annotated[Session, Depends(get_db)],
) -> ReadinessDetails:
    """Run the checks, or reuse a recent result, and set the 503. For the admin
    endpoint only: this calls the models."""
    # The login used this session. Give its connection back now: the checks can
    # take a minute, and the pool is small.
    await run_in_threadpool(db.close)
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
    """The last result: 200 if the assistant could answer then, 503 if not, if no
    check has run yet, or if the result is too old. Never starts a check."""
    last = readiness.last
    ready = last is not None and last.status == "ready" and readiness.is_fresh
    if not ready:
        response.status_code = 503
    return ReadinessResponse(
        status="ready" if ready else "not_ready",
        checked_at=last.checked_at if last else None,
    )
