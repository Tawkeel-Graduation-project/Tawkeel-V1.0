"""Expire requests no lawyer answered within REQUEST_EXPIRE_AFTER_HOURS (SCRUM-575).

See services.requests.expiry and docs/request-expiry.md. Idempotent and safe to
run often (every 15 minutes is fine). Prints counts only, never names or ids.
Exits 1 if a request failed for a reason a retry may not fix.

Run from backend/ with the same environment as the app. On a database that
already holds old requests, ALWAYS start with --dry-run: a real run closes every
overdue request at once and notifies both sides.

    uv run python -m scripts.expire_requests --dry-run
    uv run python -m scripts.expire_requests
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import timedelta
from pathlib import Path

# Run as a script, Python only sees backend/: add the repository root so that
# ``services`` imports (as load_corpus does).
BACKEND_DIR = Path(__file__).resolve().parents[1]
for _path in (BACKEND_DIR.parent, BACKEND_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from services.requests.expiry import expire_requests  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.error_tracking import report_error, report_script_errors  # noqa: E402
from app.db.session import get_engine  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dry-run", action="store_true", help="only count what would expire"
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    after = timedelta(hours=settings.request_expire_after_hours)
    with report_script_errors(settings):
        with Session(get_engine()) as db:
            result = expire_requests(db, after=after, dry_run=args.dry_run)
        if result.first_error:  # once per run, however many failed
            report_error(result.first_error)
    counts = {
        "expired": result.expired,
        "failed": result.failed,
        "retry_later": result.retry_later,
    }
    print(json.dumps({"dry_run": args.dry_run, **counts}, sort_keys=True))
    return 1 if result.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
