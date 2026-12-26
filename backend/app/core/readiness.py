"""Can the API reach its database? For the uptime monitor (SCRUM-601).

Anyone may call it, so it must stay cheap: callers share one check at a time
and reuse its result for a few seconds. The check has its own connection and
thread, never the app's pool or worker threads, so a hanging database holds up
one thread however many callers there are.
"""

import asyncio
import logging
import threading
import time
from concurrent.futures import Future

import psycopg

from app.core.config import get_settings

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 2
REUSE_SECONDS = 5

# Only touched on the event loop: (when it started, its result).
_probe: tuple[float, Future[bool]] | None = None


async def database_ready() -> bool:
    global _probe
    if _probe is None or (
        _probe[1].done() and time.monotonic() - _probe[0] >= REUSE_SECONDS
    ):
        _probe = (time.monotonic(), Future())
        threading.Thread(target=_run, args=(_probe[1],), daemon=True).start()
    result = asyncio.wrap_future(_probe[1])
    done, _ = await asyncio.wait({result}, timeout=TIMEOUT_SECONDS)
    return bool(done) and result.result()


def _run(result: Future[bool]) -> None:
    try:
        result.set_result(_database_answers())
    except Exception as exc:  # its text can name the host and user
        logger.warning("Readiness check failed (%s)", type(exc).__name__)
        result.set_result(False)


def _database_answers() -> bool:
    # Logging in is the check. A query after it could hang without a limit:
    # connect_timeout only covers the connection.
    psycopg.connect(
        get_settings().database_url, connect_timeout=TIMEOUT_SECONDS
    ).close()
    return True
