"""``GET /health/ready``: can the assistant answer right now? (SCRUM-444)

``/health`` only says that the process runs, and stays the host's liveness
check: restarting the app does not repair a model that is down. This one tries
each thing a legal answer needs. A background timer runs the checks every
``REFRESH_SECONDS`` (``app.health.keep_readiness_fresh``), and an admin can with
``GET /admin/health/ready``, which shows ``ok``, ``failed`` or ``skipped`` per part;
the reason for a failure is in the server log. Results are reused for
``CACHE_SECONDS``. The public endpoint only repeats the last result, as ready or
not, so an anonymous request never reaches the database or a model. A result older
than ``MAX_AGE_SECONDS`` counts as not ready: the timer has stopped or is stuck.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Generic, Literal, TypeVar

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from pydantic import BaseModel
from services.llm.exceptions import ModelUnverifiedError
from services.llm.provider import BaseLLMProvider
from services.rag.retrieval import QueryEmbedder
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.models import LegalChunk
from app.db.vector_store import validate_embedding

logger = logging.getLogger(__name__)

CACHE_SECONDS = 30.0
REFRESH_SECONDS = 60.0
# More than REFRESH_SECONDS + CACHE_SECONDS + CHECK_TIMEOUT_SECONDS, the oldest a
# result gets while the timer works.
MAX_AGE_SECONDS = 180.0
PROVIDER_TIMEOUT_SECONDS = 5.0
# Ollama unloads an idle embedding model, and loading it again on a CPU can take
# much longer than 5 seconds.
EMBEDDINGS_TIMEOUT_SECONDS = 60.0
# A little longer, so that a probe's own error comes first. The database and the
# model stop much earlier by themselves.
CHECK_TIMEOUT_SECONDS = EMBEDDINGS_TIMEOUT_SECONDS + 5
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "alembic"

CheckStatus = Literal["ok", "failed", "skipped"]
T = TypeVar("T")
SessionFactory = Callable[[], Session]
# Builders, not instances: wrong settings make the constructors raise, and that
# must be reported as a failed check too.
Probes = tuple[Callable[[], QueryEmbedder], Callable[[], BaseLLMProvider]]
DATABASE_CHECKS = ("database", "migrations", "law_articles")


def quick_settings(settings: Settings) -> Settings:
    """The same models with short timeouts and no retries, for health checks: a
    dead one must not keep the caller or a worker thread busy."""
    return settings.model_copy(
        update={
            "llm_timeout_seconds": PROVIDER_TIMEOUT_SECONDS,
            "openai_timeout_seconds": PROVIDER_TIMEOUT_SECONDS,
            "openai_total_deadline_seconds": PROVIDER_TIMEOUT_SECONDS,
            "llm_max_attempts": 1,
        }
    )


def embeddings_settings(settings: Settings) -> Settings:
    """Like ``quick_settings``, with time for a local model to load, but never
    more than a real question gets."""
    timeout = min(EMBEDDINGS_TIMEOUT_SECONDS, settings.llm_timeout_seconds)
    return quick_settings(settings).model_copy(update={"llm_timeout_seconds": timeout})


class ReadinessResponse(BaseModel):
    """``ready`` when no check failed. Public: no parts, no reasons."""

    status: Literal["ready", "not_ready"]
    # When the checks ran (UTC); null if they haven't since the app started.
    checked_at: datetime | None = None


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


def _in_thread(check: Coroutine[Any, Any, None]) -> None:
    """Run an async check in the probe's own thread. The time limit ends a hung
    await; ``asyncio.run`` then waits for any blocking call the check started
    with ``to_thread``, so the probe counts as running until that ends too."""

    async def limited() -> None:
        await asyncio.wait_for(check, CHECK_TIMEOUT_SECONDS)

    asyncio.run(limited())


class _Probe(Generic[T]):
    """One check in its own thread, never twice at the same time. A thread can't
    be stopped, so one that timed out may still be running: the next call waits
    for that one instead of starting another next to it."""

    def __init__(self, name: str) -> None:
        self._name = f"readiness-{name}"
        self._executor: ThreadPoolExecutor | None = None
        self.running: Future[T] | None = None

    async def run(self, check: Callable[[], T]) -> T:
        if self.running is None or self.running.done():
            if self._executor is None:
                self._executor = ThreadPoolExecutor(1, thread_name_prefix=self._name)
            self.running = self._executor.submit(check)
        return await asyncio.wait_for(
            asyncio.wrap_future(self.running), CHECK_TIMEOUT_SECONDS
        )

    def close(self) -> None:
        """Let the thread end, without waiting for a check that hangs."""
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None


class Readiness:
    """Runs the checks together; one run at a time, reused for a short while."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._last: tuple[float, ReadinessDetails] | None = None
        self._database_probe = _Probe[dict[str, CheckStatus]]("database")
        self._embeddings_probe = _Probe[None]("embeddings")
        self._llm_probe = _Probe[None]("llm")

    @property
    def last(self) -> ReadinessDetails | None:
        """The last result, however old; None before the first run."""
        return self._last[1] if self._last else None

    @property
    def is_fresh(self) -> bool:
        """The last result is recent enough to believe."""
        return (
            self._last is not None
            and time.monotonic() - self._last[0] <= MAX_AGE_SECONDS
        )

    def close(self) -> None:
        """At shutdown. A later check starts new threads."""
        for probe in (self._database_probe, self._embeddings_probe, self._llm_probe):
            probe.close()

    async def _database(
        self, session_factory: SessionFactory
    ) -> dict[str, CheckStatus]:
        try:
            return await self._database_probe.run(
                lambda: check_database(session_factory)
            )
        except Exception as exc:
            return dict.fromkeys(DATABASE_CHECKS, _failed("database", exc))

    async def _part(
        self, name: str, probe: _Probe[None], check: Callable[[], None]
    ) -> CheckStatus:
        try:
            await probe.run(check)
        except ModelUnverifiedError as exc:
            logger.warning("Readiness: %s skipped: %s", name, exc)
            return "skipped"
        except Exception as exc:
            return _failed(name, exc)
        return "ok"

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
                self._part(
                    "embeddings",
                    self._embeddings_probe,
                    lambda: _in_thread(_embeddings(build_embedder)),
                ),
                self._part(
                    "llm",
                    self._llm_probe,
                    lambda: _in_thread(_llm(build_provider)),
                ),
            )
            checks = {**database, "embeddings": embeddings, "llm": llm}
            result = ReadinessDetails(
                status="not_ready" if "failed" in checks.values() else "ready",
                checked_at=datetime.now(UTC),
                checks=checks,
            )
            self._last = (time.monotonic(), result)
            return result
