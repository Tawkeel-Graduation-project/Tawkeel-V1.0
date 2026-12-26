"""Delete idle and expired guest sessions and all their data (SCRUM-541).

Run from backend/, with the backend's environment (same env file or env group):

    uv run python -m scripts.cleanup_guests            # delete
    uv run python -m scripts.cleanup_guests --dry-run  # only report counts

Schedule it every 15 minutes (docs/integration-plan.md). Exit code 0 on
success, 1 on any failure, so the scheduler shows a failed run. A session lost
to a deadlock is not a failure: it is counted (``failed=``) and left for the
next run. Logs only counts, error types and the duration.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Callable, Sequence

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

# Cron runs this without PYTHONPATH; services/ is next to backend/.
BACKEND_DIR = Path(__file__).resolve().parents[1]
for _path in (BACKEND_DIR.parent, BACKEND_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from services.guest.cleanup import (  # noqa: E402
    cleanup_guest_sessions,
    log_summary,
)

from app.core.config import Settings, get_settings  # noqa: E402
from app.core.logging import configure_logging  # noqa: E402

logger = logging.getLogger("services.guest.cleanup")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts.cleanup_guests",
        description="Delete idle and expired guest sessions and their data.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="only report what would be deleted",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help="due sessions looked up, and orphan mappings deleted, at a time "
        "(default: GUEST_CLEANUP_BATCH_SIZE)",
    )
    return parser


def _session_factory(settings: Settings) -> Callable[[], Session]:
    engine = create_engine(settings.sqlalchemy_database_url, pool_pre_ping=True)
    return sessionmaker(bind=engine, expire_on_commit=False)


def run(
    argv: Sequence[str] | None = None,
    *,
    session_factory: Callable[[], Session] | None = None,
) -> int:
    """Run once; return the process exit code."""
    args = _parser().parse_args(argv)
    started = time.monotonic()
    try:
        settings = get_settings()
        configure_logging(settings.log_level)
        factory = session_factory or _session_factory(settings)
        with factory() as db:
            result = cleanup_guest_sessions(
                db,
                idle=timedelta(minutes=settings.guest_session_idle_minutes),
                grace=timedelta(minutes=settings.guest_cleanup_grace_minutes),
                batch_size=(
                    settings.guest_cleanup_batch_size
                    if args.batch_size is None
                    else args.batch_size
                ),
                dry_run=args.dry_run,
            )
    except Exception as exc:
        # Only the error type: messages can hold SQL parameters (session ids).
        logger.error(
            "Guest cleanup failed after %d ms: %s",
            round((time.monotonic() - started) * 1000),
            type(exc).__name__,
        )
        return 1
    log_summary(result, time.monotonic() - started)
    return 0


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
