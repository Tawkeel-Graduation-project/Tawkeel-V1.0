"""The demo accounts of docs/demo-scenario.md (SCRUM-443).

One client and three verified lawyers, all invented. There is no demo admin: an
admin can act on real users, so the script uses a real one. Each account has
a fixed id *and* a fixed ``.test`` email: the seed and the reset act on a row
only when both match, so they can never pick up a real user. Phone numbers stay
empty, because any valid Egyptian mobile number could belong to someone.

Used by ``scripts.seed --demo`` and ``scripts.reset_demo``. The password comes
from ``DEMO_PASSWORD``; it is never written here.
"""

from __future__ import annotations

import os
import sys
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, time
from typing import Any

from services.accounts.demo import DEMO_EMAIL_DOMAIN
from services.lawyers.verification_states import VerificationStatus
from services.legal.consent import missing_account_consents, record_consent
from sqlalchemy import create_engine, delete, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth.refresh_tokens import revoke_all
from app.auth.schemas import MAX_PASSWORD_LENGTH
from app.auth.security import hash_password, verify_password
from app.db.models import AvailabilityBlock, AvailabilitySlot, LawyerProfile, User

PASSWORD_ENV = "DEMO_PASSWORD"
MIN_PASSWORD_LENGTH = 12
MIN_DISTINCT_CHARS = 6
# Published in this repository's history: never acceptable on a demo site.
PUBLISHED_PASSWORDS = frozenset({"demo12345!", "tawkeel2026"})

# "db" is the Compose service name; it does not resolve outside Compose.
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "db"})


class DemoSetupError(Exception):
    """The demo command cannot run; nothing was changed."""


@dataclass(frozen=True)
class DemoAccount:
    key: str
    full_name: str
    role: str
    # weekday: 0 = Monday ... 6 = Sunday; local Africa/Cairo times
    slots: tuple[tuple[int, time, time], ...] = ()
    profile: dict[str, Any] = field(default_factory=dict)

    @property
    def email(self) -> str:
        return f"{self.key}@{DEMO_EMAIL_DOMAIN}"

    @property
    def user_id(self) -> uuid.UUID:
        return uuid.uuid5(uuid.NAMESPACE_DNS, self.email)

    @property
    def profile_id(self) -> uuid.UUID:
        return uuid.uuid5(uuid.NAMESPACE_DNS, f"profile.{self.email}")


CLIENT = DemoAccount("client", "ياسين الدهشوري", "client")
# Same speciality as the demo case: ranks first, on rating.
LAWYER_FIRST = DemoAccount(
    "lawyer1",
    "شيرين البنهاوي",
    "lawyer",
    slots=((6, time(10), time(14)), (1, time(10), time(14))),
    profile={
        "niches": ["labor", "civil"],
        "city": "القاهرة",
        "fee_min": 1000,
        "fee_max": 2500,
        "years_experience": 12,
        "rating": 4.7,
        "bio": "قضايا الفصل والأجور ومستحقات نهاية الخدمة.",
        "bar_card_number": "DEMO-0001",
    },
)
LAWYER_SECOND = DemoAccount(
    "lawyer2",
    "مازن الشرنوبي",
    "lawyer",
    slots=((0, time(12), time(17)), (2, time(12), time(17))),
    profile={
        "niches": ["labor", "commercial"],
        "city": "الجيزة",
        "fee_min": 800,
        "fee_max": 1800,
        "years_experience": 7,
        "rating": 4.4,
        "bio": "عقود العمل ومنازعات الشركات.",
        "bar_card_number": "DEMO-0002",
    },
)
# The highest rating, but another speciality: must not appear for a labour case.
LAWYER_OTHER = DemoAccount(
    "lawyer3",
    "رحاب السنهوتي",
    "lawyer",
    slots=((3, time(9), time(13)), (6, time(9), time(13))),
    profile={
        "niches": ["personal_status"],
        "city": "القاهرة",
        "fee_min": 700,
        "fee_max": 1500,
        "years_experience": 15,
        "rating": 4.9,
        "bio": "قضايا الأسرة والأحوال الشخصية.",
        "bar_card_number": "DEMO-0003",
    },
)

DEMO_ACCOUNTS = (CLIENT, LAWYER_FIRST, LAWYER_SECOND, LAWYER_OTHER)
DEMO_USER_IDS = tuple(a.user_id for a in DEMO_ACCOUNTS)
DEMO_PROFILE_IDS = tuple(a.profile_id for a in DEMO_ACCOUNTS if a.role == "lawyer")


# --- environment ------------------------------------------------------------


def demo_password() -> str:
    """``DEMO_PASSWORD``, refused when missing, weak or already published."""
    value = os.environ.get(PASSWORD_ENV, "")
    if not value:
        raise DemoSetupError(f"Set {PASSWORD_ENV} first: there is no default password.")
    if value.lower() in PUBLISHED_PASSWORDS:
        raise DemoSetupError(f"{PASSWORD_ENV} is a password published in the repo.")
    if (
        not MIN_PASSWORD_LENGTH <= len(value) <= MAX_PASSWORD_LENGTH
        or len(set(value)) < MIN_DISTINCT_CHARS
        or value != value.strip()
    ):
        raise DemoSetupError(
            f"{PASSWORD_ENV} must have {MIN_PASSWORD_LENGTH}-{MAX_PASSWORD_LENGTH} "
            f"characters, at least {MIN_DISTINCT_CHARS} different ones, and no "
            "spaces around it."
        )
    return value


def database_url() -> str:
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        raise DemoSetupError("DATABASE_URL is not set.")
    try:
        make_url(url)
    except (ValueError, SQLAlchemyError):
        # Never echo it, nor the error: both can hold the database password.
        raise DemoSetupError("DATABASE_URL is not a valid URL.") from None
    return url


def database_name(url: str) -> str:
    """The database this URL opens; empty when the URL doesn't name it."""
    parsed = make_url(url)
    name = parsed.query.get("dbname") or parsed.database or ""
    return name if isinstance(name, str) else name[-1]


def database_hosts(url: str) -> list[str]:
    """Every host this URL may connect to. libpq also reads ``?host=``,
    ``?hostaddr=``, ``PGHOST`` and ``PGHOSTADDR``, so they count too."""
    parsed = make_url(url)
    named: list[str] = [parsed.host] if parsed.host else []
    for option in ("host", "hostaddr"):
        value = parsed.query.get(option)
        if value:
            named += [value] if isinstance(value, str) else list(value)
    if not named:
        named = [os.environ.get("PGHOST") or "localhost"]
    # Used even when the URL names a host: the address wins over the name.
    if not parsed.query.get("hostaddr"):
        named.append(os.environ.get("PGHOSTADDR", ""))
    return [h.strip() for part in named for h in part.split(",") if h.strip()]


def uses_service(url: str) -> bool:
    """True if libpq may read the host from a connection service file, which we
    don't parse."""
    return any(key in make_url(url).query for key in ("service", "servicefile")) or any(
        os.environ.get(name) for name in ("PGSERVICE", "PGSERVICEFILE")
    )


def is_local_database(url: str) -> bool:
    """By host name only. A tunnel (``ssh -L``, a cloud proxy) to a deployed
    database looks local too, so never rely on this alone."""
    return not uses_service(url) and all(
        h.lower() in LOCAL_HOSTS for h in database_hosts(url)
    )


def describe_database(url: str) -> str:
    """Host and database name only: never the user or the password."""
    label = f"{', '.join(database_hosts(url))}/{database_name(url)}"
    return f"{label} (or what the service file says)" if uses_service(url) else label


def make_engine(url: str):
    return create_engine(make_url(url).set(drivername="postgresql+psycopg"))


def report_failure(command: str, exc: SQLAlchemyError) -> int:
    """Exit code 1 and the class name only: driver messages can quote values."""
    print(
        f"{command} failed ({type(exc).__name__}); nothing was changed. Check that "
        "the database is reachable and its migrations are up to date.",
        file=sys.stderr,
    )
    return 1


# --- accounts ---------------------------------------------------------------


def _is_tombstone(user: User) -> bool:
    """A demo account whose data was deleted from the app (SCRUM-560)."""
    return (
        user.deleted_at is not None
        and user.email == f"deleted-{user.id}@deleted.invalid"
    )


def find_demo_users(session: Session) -> dict[str, User | None]:
    """The demo users that exist, by account key, locked for this transaction.

    Raises ``DemoSetupError`` when a row matches only the id or only the email,
    or has another role: that is not our account, so nothing may touch it.
    """
    found: dict[str, User | None] = {}
    for account in DEMO_ACCOUNTS:
        by_id = session.get(User, account.user_id, with_for_update=True)
        by_email = session.scalar(
            select(User).where(func.lower(User.email) == account.email)
        )
        ours = by_id is not None and (
            by_email is by_id or (by_email is None and _is_tombstone(by_id))
        )
        if (by_id is not None or by_email is not None) and not ours:
            raise DemoSetupError(
                f"{account.email}: a different account uses this email or id. "
                "Nothing was changed."
            )
        if by_id is not None and by_id.role != account.role:
            raise DemoSetupError(
                f"{account.email}: expected role {account.role}, found "
                f"{by_id.role}. Nothing was changed."
            )
        for profile in session.scalars(
            select(LawyerProfile).where(
                (LawyerProfile.id == account.profile_id)
                | (LawyerProfile.user_id == account.user_id)
            )
        ):
            if (profile.id, profile.user_id) != (account.profile_id, account.user_id):
                raise DemoSetupError(
                    f"{account.email}: unexpected lawyer profile. Nothing was changed."
                )
        found[account.key] = by_id
    return found


def _restore_user(
    session: Session, user: User, account: DemoAccount, password: str
) -> None:
    now = datetime.now(UTC)
    user.email = account.email
    user.full_name = account.full_name
    user.phone = None
    user.deleted_at = None
    if not verify_password(password, user.password_hash)[0]:
        user.password_hash = hash_password(password)
        user.password_changed_at = now  # ends the old password's access tokens
        # And its refresh tokens, as in services.accounts.service.set_password.
        session.flush()
        revoke_all(session, user.id)
    # The .test address cannot receive the verification email (SCRUM-562).
    user.email_verified_at = user.email_verified_at or now


def _restore_profile(session: Session, account: DemoAccount) -> None:
    profile = session.get(LawyerProfile, account.profile_id)
    if profile is None:
        profile = LawyerProfile(id=account.profile_id, user_id=account.user_id)
        session.add(profile)
    for name, value in account.profile.items():
        setattr(profile, name, value)
    profile.verified = True
    profile.verification_status = VerificationStatus.APPROVED.value
    profile.verified_at = profile.verified_at or datetime.now(UTC).replace(tzinfo=None)
    profile.verified_by = None
    profile.submitted_at = None
    profile.decided_at = None
    profile.rejection_reason_code = None
    profile.rejection_note = None
    session.flush()

    slots = session.scalars(
        select(AvailabilitySlot).where(AvailabilitySlot.lawyer_id == profile.id)
    ).all()
    current = sorted((s.weekday, s.start_time, s.end_time) for s in slots)
    if current != sorted(account.slots):
        for slot in slots:
            session.delete(slot)
        for weekday, start, end in account.slots:
            session.add(
                AvailabilitySlot(
                    lawyer_id=profile.id,
                    weekday=weekday,
                    start_time=start,
                    end_time=end,
                )
            )
    # Time off would change the ranking from one rehearsal to the next.
    session.execute(
        delete(AvailabilityBlock).where(AvailabilityBlock.lawyer_id == profile.id)
    )


def ensure_demo_accounts(session: Session, password: str) -> int:
    """Create the missing demo accounts and restore the others to their
    starting values. Returns how many were created. The caller commits."""
    found = find_demo_users(session)
    created = 0
    for account in DEMO_ACCOUNTS:
        user = found[account.key]
        if user is None:
            user = User(
                id=account.user_id,
                email=account.email,
                role=account.role,
                password_hash=hash_password(password),
            )
            session.add(user)
            created += 1
        _restore_user(session, user, account, password)
        session.flush()
        if account.role == "lawyer":
            _restore_profile(session, account)
        for doc in missing_account_consents(session, user.id):
            record_consent(session, user.id, doc)
    session.flush()
    return created
