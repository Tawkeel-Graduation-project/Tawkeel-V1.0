"""Delete lawyer verification images that are no longer needed (SCRUM-556).

Approved lawyers' leftovers, rejected lawyers' images after
VERIFICATION_REJECTED_RETENTION_DAYS, deleted users' images, and orphans. See
services.lawyers.verification_purge and docs/verification.md. Idempotent and
safe to run often (every hour is fine). Prints counts only, never names or ids.

Run from backend/ with the same environment as the app (DATABASE_URL,
VERIFICATION_STORAGE_DIR, VERIFICATION_ENCRYPTION_KEY):

    uv run python -m scripts.purge_verification_documents --dry-run
    uv run python -m scripts.purge_verification_documents
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

# Run as a script, Python only sees backend/: add the repository root so that
# ``services`` imports (as load_corpus does).
BACKEND_DIR = Path(__file__).resolve().parents[1]
for _path in (BACKEND_DIR.parent, BACKEND_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from services.lawyers.verification_purge import (  # noqa: E402
    purge_verification_documents,
)
from services.security.verification_storage import (  # noqa: E402
    EncryptedVerificationStore,
)
from sqlalchemy.orm import Session  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.error_tracking import report_script_errors  # noqa: E402
from app.db.session import get_engine  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dry-run", action="store_true", help="only count what would be deleted"
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    with report_script_errors(settings), Session(get_engine()) as db:
        counts = purge_verification_documents(
            db,
            EncryptedVerificationStore(),
            now=datetime.now(UTC),
            retention_days=settings.verification_rejected_retention_days,
            dry_run=args.dry_run,
        )
    print(json.dumps({"dry_run": args.dry_run, **counts}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
