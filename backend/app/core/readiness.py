"""``GET /health/ready``: can the assistant answer right now? (SCRUM-444)

``/health`` only says that the process runs, and stays the host's liveness
check: restarting the app does not repair a model that is down. This one tries
each thing a legal answer needs. It is public, so it only says ready or not. An
admin sees ``ok``, ``failed`` or ``skipped`` per part at
``GET /admin/health/ready``; the reason for a failure is in the server log.
Results are reused for ``CACHE_SECONDS``, so calling it often costs nothing.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Literal

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from pydantic import BaseModel
from services.llm.provider import BaseLLMProvider
from services.rag.retrieval import QueryEmbedder
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import LegalChunk
from app.db.vector_store import validate_embedding

logger = logging.getLogger(__name__)

CACHE_SECONDS = 30.0
CHECK_TIMEOUT_SECONDS = 10.0
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "alembic"

CheckStatus = Literal["ok", "failed", "skipped"]
SessionFactory = Callable[[], Session]
# Builders, not instances: wrong settings make the constructors raise, and that
# must be reported as a failed check too.
Probes = tuple[Callable[[], QueryEmbedder], Callable[[], BaseLLMProvider]]
DATABASE_CHECKS = ("database", "migrations", "law_articles")


class ReadinessResponse(BaseModel):
    """``ready`` when no check failed. Public: no parts, no reasons."""

    status: Literal["ready", "not_ready"]


class ReadinessDetails(ReadinessResponse):
    """For admins."""

    checks: dict[str, CheckStatus]


class CheckFailed(Exception):
    """A check ran and the answer is no; the message is only logged."""


def _expected_revisions() -> set[str] | None:
    """The newest migrations in the code, or None if they are not there. The
    image has them next to ``app/`` (``/app/alembic``, SCRUM-599)."""
    if not MIGRATIONS_DIR.is_dir():
        return None
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR).replace("%", "%%"))
    return set(ScriptDirectory.from_config(config).get_heads()) or None


def _failed(name: str, exc: BaseException) -> CheckStatus:
    # Driver and HTTP errors can hold hosts or parts of a key: log their type.
    reason = str(exc) if isinstance(exc, CheckFailed) else type(exc).__name__
    logger.warning("Readiness: %s failed: %s", name, reason)
    return "failed"


def check_database(session_factory: SessionFactory) -> dict[str, CheckStatus]:
    """The connection, the migration version and the law articles. The factory's
    engine sets the time limits (``app.db.session.probe_session``)."""
    checks: dict[str, CheckStatus] = dict.fromkeys(DATABASE_CHECKS, "failed")
    try:
        with session_factory() as session:
            session.execute(text("SELECT 1"))
            checks["database"] = "ok"
            try:
                expected = _expected_revisions()
                if expected is None and get_settings().is_production:
                    raise CheckFailed("the migration files are not in the image")
                elif expected is None:
                    checks["migrations"] = "skipped"
                else:
                    context = MigrationContext.configure(session.connection())
                    if set(context.get_current_heads()) != expected:
                        raise CheckFailed("the database is not at the newest migration")
                    checks["migrations"] = "ok"
            except Exception as exc:
                checks["migrations"] = _failed("migrations", exc)
                session.rollback()
            try:
                found = session.scalar(
                    select(LegalChunk.id)
                    .where(
                        LegalChunk.source_type == "law",
                        LegalChunk.embedding.is_not(None),
                    )
                    .limit(1)
                )
                if found is None:
                    raise CheckFailed("no law articles are loaded")
                checks["law_articles"] = "ok"
            except Exception as exc:
                checks["law_articles"] = _failed("law_articles", exc)
    except Exception as exc:
        checks["database"] = _failed("database", exc)
    return checks


async def _embeddings(build: Callable[[], QueryEmbedder]) -> None:
    validate_embedding(await build().embed_query("فحص"))


async def _llm(build: Callable[[], BaseLLMProvider]) -> None:
    if not await build().health_check():
        raise CheckFailed("the model did not answer its health check")


async def _run(name: str, check: Awaitable[None]) -> CheckStatus:
    try:
        await asyncio.wait_for(check, CHECK_TIMEOUT_SECONDS)
    except Exception as exc:
        return _failed(name, exc)
    return "ok"


class Readiness:
    """Runs the checks together; one run at a time, reused for a short while."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._last: tuple[float, ReadinessDetails] | None = None
        self._executor = ThreadPoolExecutor(1, thread_name_prefix="readiness-db")
        self._probe: Future[dict[str, CheckStatus]] | None = None

    async def _database(
        self, session_factory: SessionFactory
    ) -> dict[str, CheckStatus]:
        """A thread can't be stopped, so one that timed out may still be running.
        Wait for that one instead of starting another next to it."""
        if self._probe is None or self._probe.done():
            self._probe = self._executor.submit(check_database, session_factory)
        try:
            return await asyncio.wait_for(
                asyncio.wrap_future(self._probe), CHECK_TIMEOUT_SECONDS
            )
        except Exception as exc:
            return dict.fromkeys(DATABASE_CHECKS, _failed("database", exc))

    async def check(
        self,
        session_factory: SessionFactory,
        build_embedder: Callable[[], QueryEmbedder],
        build_provider: Callable[[], BaseLLMProvider],
    ) -> ReadinessDetails:
        async with self._lock:
            if self._last and time.monotonic() - self._last[0] < CACHE_SECONDS:
                return self._last[1]
            database, embeddings, llm = await asyncio.gather(
                self._database(session_factory),
                _run("embeddings", _embeddings(build_embedder)),
                _run("llm", _llm(build_provider)),
            )
            checks = {**database, "embeddings": embeddings, "llm": llm}
            result = ReadinessDetails(
                status="not_ready" if "failed" in checks.values() else "ready",
                checks=checks,
            )
            self._last = (time.monotonic(), result)
            return result
