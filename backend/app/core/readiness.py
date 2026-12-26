"""``GET /health/ready``: can the assistant answer right now? (SCRUM-444)

``/health`` only says that the process runs, and stays the host's liveness
check: restarting the app does not repair a model that is down. This one tries
each thing a legal answer needs. It is public, so it reports ``ok``, ``failed``
or ``skipped`` per part and nothing else; the reason is in the server log.
Results are reused for ``CACHE_SECONDS``, so calling it often costs nothing.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable
from pathlib import Path
from typing import Literal

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from pydantic import BaseModel
from services.llm.provider import BaseLLMProvider
from services.rag.retrieval import QueryEmbedder
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import LegalChunk
from app.db.vector_store import validate_embedding

logger = logging.getLogger(__name__)

CACHE_SECONDS = 30.0
CHECK_TIMEOUT_SECONDS = 10.0
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "alembic"

CheckStatus = Literal["ok", "failed", "skipped"]
Probes = tuple[QueryEmbedder, BaseLLMProvider]


class ReadinessResponse(BaseModel):
    """``ready`` when no check failed."""

    status: Literal["ready", "not_ready"]
    checks: dict[str, CheckStatus]


class CheckFailed(Exception):
    """A check ran and the answer is no; the message is only logged."""


def _expected_revisions() -> set[str] | None:
    """The newest migrations in the code, or None if they are not shipped."""
    if not MIGRATIONS_DIR.is_dir():
        return None
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR).replace("%", "%%"))
    return set(ScriptDirectory.from_config(config).get_heads())


def _failed(name: str, exc: BaseException) -> CheckStatus:
    # Driver and HTTP errors can hold hosts or parts of a key: log their type.
    reason = str(exc) if isinstance(exc, CheckFailed) else type(exc).__name__
    logger.warning("Readiness: %s failed: %s", name, reason)
    return "failed"


def check_database(session_factory: sessionmaker[Session]) -> dict[str, CheckStatus]:
    """The connection, the migration version and the law articles."""
    checks: dict[str, CheckStatus] = dict.fromkeys(
        ("database", "migrations", "law_articles"), "failed"
    )
    try:
        with session_factory() as session:
            session.execute(text("SET LOCAL statement_timeout = '5s'"))
            checks["database"] = "ok"
            try:
                expected = _expected_revisions()
                if expected is None:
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


async def _embeddings(embedder: QueryEmbedder) -> None:
    validate_embedding(await embedder.embed_query("فحص"))


async def _llm(provider: BaseLLMProvider) -> None:
    if not await provider.health_check():
        raise CheckFailed("the model did not answer its health check")


async def _run(name: str, check: Awaitable[None]) -> CheckStatus:
    try:
        await asyncio.wait_for(check, CHECK_TIMEOUT_SECONDS)
    except Exception as exc:
        return _failed(name, exc)
    return "ok"


async def _database(session_factory: sessionmaker[Session]) -> dict[str, CheckStatus]:
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(check_database, session_factory), CHECK_TIMEOUT_SECONDS
        )
    except TimeoutError as exc:
        failed = _failed("database", exc)
        return dict.fromkeys(("database", "migrations", "law_articles"), failed)


class Readiness:
    """Runs the checks together; one run at a time, reused for a short while."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._last: tuple[float, ReadinessResponse] | None = None

    async def check(
        self,
        session_factory: sessionmaker[Session],
        embedder: QueryEmbedder,
        provider: BaseLLMProvider,
    ) -> ReadinessResponse:
        async with self._lock:
            if self._last and time.monotonic() - self._last[0] < CACHE_SECONDS:
                return self._last[1]
            database, embeddings, llm = await asyncio.gather(
                _database(session_factory),
                _run("embeddings", _embeddings(embedder)),
                _run("llm", _llm(provider)),
            )
            checks = {**database, "embeddings": embeddings, "llm": llm}
            result = ReadinessResponse(
                status="not_ready" if "failed" in checks.values() else "ready",
                checks=checks,
            )
            self._last = (time.monotonic(), result)
            return result
