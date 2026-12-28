"""One-off: lock the old seed accounts that still have the published password,
and unverify the old seed lawyers.

``scripts.seed`` has its password in this public repository, and it was run on
the deployed database, admin account included. For each account that seed
creates (matched by its fixed email) that still accepts that password, this
sets a random one through ``services.accounts.service.set_password``, which also
ends the account's sessions and writes its audit entry. Nobody needs the new
passwords, so they are never shown, logged or saved.

An account whose password was already changed is left alone and reported.

Locking does not hide a lawyer, so every verified lawyer with an
``@tawkeel.test`` address is also unverified, whatever their password: nobody can
register that address, so they are all invented. It goes through
``services.lawyers.profile.set_verified`` (audited, as the system actor). The
demo lawyers (``@demo.tawkeel.test``) are not touched.

Run from backend/, with DATABASE_URL set in the shell (``.env`` is not read):

    uv run python -m scripts.lock_seed_accounts          # dry run, no changes
    uv run python -m scripts.lock_seed_accounts --yes    # lock and unverify
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from dataclasses import dataclass, field
from pathlib import Path

# ``services/`` sits next to backend/: importable without setting PYTHONPATH.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.accounts.service import set_password  # noqa: E402
from services.audit.timeline import SYSTEM_ACTOR_ID  # noqa: E402
from services.lawyers.profile import set_verified  # noqa: E402
from sqlalchemy import create_engine, func, select  # noqa: E402
from sqlalchemy.engine import URL, make_url  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.auth.security import verify_password  # noqa: E402
from app.db.models import LawyerProfile, User  # noqa: E402
from scripts.seed import DEMO_PASSWORD as PUBLISHED_PASSWORD  # noqa: E402
from scripts.seed import USERS  # noqa: E402

SEED_EMAILS = tuple(u["email"] for u in USERS)
SEED_DOMAIN = "@tawkeel.test"


@dataclass
class LockResult:
    open: list[User] = field(default_factory=list)  # had the published password
    changed: list[User] = field(default_factory=list)  # already another password
    missing: list[str] = field(default_factory=list)
    lawyers: list[User] = field(default_factory=list)  # were verified


def lock_seed_accounts(session: Session, *, write: bool) -> LockResult:
    """Find the seed accounts and verified seed lawyers and, with ``write``,
    lock the open accounts and unverify the lawyers. The caller commits."""
    result = LockResult()
    for email in SEED_EMAILS:
        query = select(User).where(User.email == email)
        user = session.scalar(query.with_for_update() if write else query)
        if user is None:
            result.missing.append(email)
        elif verify_password(PUBLISHED_PASSWORD, user.password_hash)[0]:
            result.open.append(user)
            if write:
                set_password(session, user, secrets.token_urlsafe(32))
        else:
            result.changed.append(user)

    verified = session.execute(
        select(LawyerProfile.id, User)
        .join(User, LawyerProfile.user_id == User.id)
        .where(
            LawyerProfile.verified.is_(True),
            func.lower(User.email).endswith(SEED_DOMAIN, autoescape=True),
        )
        .order_by(User.email)
    ).all()
    for profile_id, user in verified:
        result.lawyers.append(user)
        if write:
            set_verified(session, profile_id, False, actor_id=SYSTEM_ACTOR_ID)
    return result


def _database_url() -> URL | None:
    try:
        url = make_url(os.environ["DATABASE_URL"].strip())
        return url.set(drivername="postgresql+psycopg")
    except (KeyError, ValueError, SQLAlchemyError):
        return None  # never echo it: it holds the database password


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.lock_seed_accounts")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="show the accounts only (the default)"
    )
    mode.add_argument(
        "--yes", action="store_true", help="lock the accounts and unverify the lawyers"
    )
    write = parser.parse_args(argv).yes

    url = _database_url()
    if url is None:
        print("DATABASE_URL is missing or not a valid URL.", file=sys.stderr)
        return 2
    print(f"Database: {url.host or 'localhost'}/{url.database}")

    lines: list[str] = []
    try:
        with Session(create_engine(url)) as session, session.begin():
            result = lock_seed_accounts(session, write=write)
            for user in result.open:
                action = "LOCKED" if write else "WOULD LOCK"
                lines.append(f"  {action}: {user.email} ({user.role})")
            for user in result.changed:
                when = user.password_changed_at
                since = f"on {when:%Y-%m-%d %H:%M %Z}" if when else "date not recorded"
                lines.append(
                    f"  LEFT ALONE, password already changed ({since}): "
                    f"{user.email} ({user.role})"
                )
            action = "UNVERIFIED" if write else "WOULD UNVERIFY"
            lines += [f"  {action}: {user.email}" for user in result.lawyers]
            lines += [f"  not in this database: {email}" for email in result.missing]
    except SQLAlchemyError as exc:
        # The class name only: driver messages can quote values.
        print(
            f"Failed ({type(exc).__name__}); nothing was changed. Check that the "
            "database is reachable and its migrations are up to date.",
            file=sys.stderr,
        )
        return 1

    print("\n".join(lines))
    if write:
        print(
            f"Done: {len(result.open)} account(s) locked, "
            f"{len(result.lawyers)} lawyer(s) unverified."
        )
    else:
        print(
            f"Dry run, nothing was changed: {len(result.open)} account(s) to lock, "
            f"{len(result.lawyers)} lawyer(s) to unverify. Run again with --yes."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
