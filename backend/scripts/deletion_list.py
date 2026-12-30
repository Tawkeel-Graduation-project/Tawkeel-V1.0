"""Save or re-apply the list of deletions a restore must not undo (SCRUM-518).

``save`` adds the deletions the database records to BACKUP_DIR/deletions.json
(ids and times only); run it every 10 minutes. ``reapply`` deletes them again;
scripts.restore_database already does it, so use it only if that step failed.
Both are safe to run again. Prints counts only. See docs/backups.md.

    uv run python -m scripts.deletion_list save
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Run as a script, Python only sees backend/: add the repository root so that
# ``services`` imports (as load_corpus does).
BACKEND_DIR = Path(__file__).resolve().parents[1]
for _path in (BACKEND_DIR.parent, BACKEND_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from services.security.deletion_list import (  # noqa: E402
    DeletionListError,
    load_deletion_list,
    reapply_deletions,
    save_deletion_list,
)
from services.security.verification_storage import (  # noqa: E402
    EncryptedVerificationStore,
)
from sqlalchemy.orm import Session  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.error_tracking import report_script_errors  # noqa: E402
from app.db.session import create_app_engine  # noqa: E402
from scripts.backup_database import DELETIONS  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("save", "reapply"))
    args = parser.parse_args(argv)
    settings = get_settings()
    try:
        with (
            report_script_errors(settings),
            Session(create_app_engine(settings.sqlalchemy_database_url)) as db,
        ):
            if settings.backup_dir is None or not settings.backup_dir.is_dir():
                raise DeletionListError("BACKUP_DIR must be an existing folder")
            path = settings.backup_dir / DELETIONS
            if args.action == "save":
                counts, refused = save_deletion_list(db, path), []
            else:
                store = EncryptedVerificationStore(settings.verification_storage_dir)
                counts, refused = reapply_deletions(db, store, load_deletion_list(path))
    except DeletionListError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(counts, sort_keys=True))
    if refused:
        print(f"ERROR: refused: {', '.join(map(str, refused))}", file=sys.stderr)
    return 1 if refused else 0


if __name__ == "__main__":
    raise SystemExit(main())
