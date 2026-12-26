"""Seed the database with synthetic accounts.

Run from backend/:

    ALLOW_DEV_SEED=1 uv run python -m scripts.seed    # development accounts
    uv run python -m scripts.seed --demo              # the demo accounts (SCRUM-443)

The development accounts below use a password published in this file, so that
mode refuses any database that is not local. A tunnel to a deployed database
looks local, so it also needs ALLOW_DEV_SEED=1: set it for the one command, after
checking what DATABASE_URL points at, never in .env or a shell profile.

A deployed database gets ``--demo`` only: its password comes from ``DEMO_PASSWORD``
(``scripts.demo_data``).
"""

import argparse
import os
import sys
from datetime import UTC, datetime, time

from argon2 import PasswordHasher
from services.legal.consent import missing_account_consents, record_consent
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import (
    AvailabilityBlock,
    AvailabilitySlot,
    LawyerProfile,
    User,
)
from scripts.demo_data import (
    DEMO_ACCOUNTS,
    DemoSetupError,
    database_url,
    demo_password,
    describe_database,
    ensure_demo_accounts,
    is_local_database,
    make_engine,
    report_failure,
)

ALLOW_ENV = "ALLOW_DEV_SEED"
DEMO_PASSWORD = "Demo12345!"  # published: development databases only

# weekday: 0 = Monday ... 6 = Sunday (SCRUM-378); local Africa/Cairo times
USERS = [
    {
        "full_name": "Demo Admin",
        "email": "admin@tawkeel.test",
        "role": "admin",
    },
    {
        "full_name": "Mohammed Elgazar",
        "email": "mohammed_g.client@tawkeel.test",
        "role": "client",
    },
    {
        "full_name": "Mariam Amgad",
        "email": "mariam.client@tawkeel.test",
        "role": "client",
    },
    {
        "full_name": "Manal Anwer",
        "email": "manal_anwer.lawyer@tawkeel.test",
        "role": "lawyer",
        "profile": {
            "niches": ["labor", "civil"],
            "city": "Cairo",
            "fee_min": 300,
            "fee_max": 600,
            "years_experience": 8,
            "rating": 4.6,  # demo value (SCRUM-352)
            "bio": "Labor and civil disputes.",
            "verified": True,
        },
        "slots": [(1, time(10), time(14)), (6, time(10), time(14))],
    },
    {
        "full_name": "Esraa Alaa",
        "email": "esraa_basic.lawyer@tawkeel.test",
        "role": "lawyer",
        "profile": {
            "niches": ["personal_status"],
            "city": "Tanta",
            "fee_min": 200,
            "fee_max": 400,
            "years_experience": 5,
            "rating": 4.8,  # demo value (SCRUM-352)
            "bio": "Family and personal status cases.",
            "verified": True,
        },
        "slots": [(0, time(12), time(17)), (2, time(12), time(17))],
    },
    {
        "full_name": "Noura shousha",
        "email": "nr_shousha.lawyer@tawkeel.test",
        "role": "lawyer",
        "profile": {
            "niches": ["commercial", "real_estate"],
            "city": "Alexandria",
            "fee_min": 800,
            "fee_max": 1500,
            "years_experience": 15,
            "rating": 4.3,  # demo value (SCRUM-352)
            "bio": "Commercial contracts and real estate.",
            "verified": True,
        },
        "slots": [(3, time(9), time(13)), (6, time(9), time(13))],
    },
    {
        "full_name": "Omar shaheen",
        "email": "omar_sh.lawyer@tawkeel.test",
        "role": "lawyer",
        "profile": {
            "niches": ["criminal"],
            "city": "Cairo",
            "fee_min": 500,
            "fee_max": 1000,
            "years_experience": 10,
            "bio": "Criminal defense.",
            "verified": False,  # not yet verified by the admin
        },
        "slots": [(1, time(15), time(19)), (3, time(15), time(19))],
    },
]


def _ensure_consents(session: Session, user: User) -> None:
    """Demo accounts accept the current terms and privacy (SCRUM-558), so they
    can log in and use the app. Real users accept them at /auth/register."""
    for doc in missing_account_consents(session, user.id):
        record_consent(session, user.id, doc)


def _ensure_verified(user: User) -> None:
    """Demo accounts never show as unverified (SCRUM-562); their .test
    addresses cannot receive the verification email."""
    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(UTC)


def seed(session: Session) -> int:
    hasher = PasswordHasher()
    created = 0

    for data in USERS:
        exists = session.scalar(select(User).where(User.email == data["email"]))
        if exists:
            _ensure_consents(session, exists)
            _ensure_verified(exists)
            continue

        user = User(
            full_name=data["full_name"],
            email=data["email"],
            role=data["role"],
            password_hash=hasher.hash(DEMO_PASSWORD),
            email_verified_at=datetime.now(UTC),
        )
        session.add(user)
        session.flush()  # gives the user its id

        if data["role"] == "lawyer":
            profile = LawyerProfile(user_id=user.id, **data["profile"])
            session.add(profile)
            session.flush()

            for weekday, start, end in data["slots"]:
                session.add(
                    AvailabilitySlot(
                        lawyer_id=profile.id,
                        weekday=weekday,
                        start_time=start,
                        end_time=end,
                    )
                )

            # one example blocked period (a court day)
            session.add(
                AvailabilityBlock(
                    lawyer_id=profile.id,
                    starts_at=datetime(2026, 12, 1, 9, 0),
                    ends_at=datetime(2026, 12, 1, 17, 0),
                    reason="court",
                )
            )

        _ensure_consents(session, user)
        created += 1

    session.commit()
    return created


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.seed")
    parser.add_argument(
        "--demo",
        action="store_true",
        help="create or restore the demo accounts; needs DEMO_PASSWORD",
    )
    args = parser.parse_args(argv)
    try:
        password = demo_password() if args.demo else None
        url = database_url()
        print(f"Database: {describe_database(url)}")
        if password is None and not is_local_database(url):
            raise DemoSetupError(
                "the development accounts have a published password and this "
                "database is not local. Use: python -m scripts.seed --demo"
            )
        if password is None and os.environ.get(ALLOW_ENV) != "1":
            raise DemoSetupError(
                "the development accounts have a published password. If the "
                "database above is your own development one, and not a tunnel to "
                f"a deployed one, run again with {ALLOW_ENV}=1."
            )
        with Session(make_engine(url)) as session:
            if password is None:
                created = seed(session)
            else:
                created = ensure_demo_accounts(session, password)
                session.commit()
    except DemoSetupError as exc:
        print(f"Seed refused: {exc}", file=sys.stderr)
        return 2
    except SQLAlchemyError as exc:
        return report_failure("Seed", exc)
    print(f"Seed finished: {created} new users created.")
    if password is not None:
        for account in DEMO_ACCOUNTS:
            print(f"  {account.role}: {account.email}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
