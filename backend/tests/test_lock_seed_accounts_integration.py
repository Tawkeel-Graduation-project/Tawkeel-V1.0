"""The one-off that locks the old seed accounts, against PostgreSQL."""

import os
import uuid

import pytest
from fastapi.testclient import TestClient
from services.accounts.service import set_password
from services.audit.timeline import SYSTEM_ACTOR_ID
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.auth.rate_limit import InMemoryRateLimiter, get_login_rate_limiter
from app.auth.security import hash_password, verify_password
from app.db.models import AuditEvent, LawyerProfile, User
from app.db.session import get_db
from app.main import app
from scripts import lock_seed_accounts as module
from scripts.lock_seed_accounts import SEED_EMAILS, main
from scripts.seed import DEMO_PASSWORD, USERS, seed

test_db_url = os.environ.get("TEST_DATABASE_URL")
if not test_db_url:
    if os.environ.get("CI"):
        pytest.fail(
            "TEST_DATABASE_URL is required in CI but was not set.", pytrace=False
        )
    pytest.skip(
        "TEST_DATABASE_URL is not set; skipping database integration tests.",
        allow_module_level=True,
    )

ADMIN = USERS[0]["email"]


@pytest.fixture
def db(monkeypatch):
    """A seeded database; ``main`` runs inside this test's transaction."""
    engine = create_engine(
        test_db_url.replace("postgresql://", "postgresql+psycopg://", 1)
    )
    connection = engine.connect()
    transaction = connection.begin()

    def session(bind=connection):
        return Session(bind=bind, join_transaction_mode="create_savepoint")

    monkeypatch.setenv("DATABASE_URL", test_db_url)
    monkeypatch.setattr(module, "create_engine", lambda url: connection)
    monkeypatch.setattr(module, "Session", session)
    with session() as db:
        seed(db)
        yield db
    transaction.rollback()
    connection.close()
    engine.dispose()


def _user(db: Session, email: str) -> User:
    db.expire_all()
    return db.scalar(select(User).where(User.email == email))


def _open(db: Session) -> list[str]:
    return [
        email
        for email in SEED_EMAILS
        if verify_password(DEMO_PASSWORD, _user(db, email).password_hash)[0]
    ]


def _password_events(db: Session, email: str) -> list[AuditEvent]:
    return db.scalars(
        select(AuditEvent).where(
            AuditEvent.actor_id == _user(db, email).id,
            AuditEvent.action == "account.password_changed",
        )
    ).all()


@pytest.mark.parametrize("argv", [[], ["--dry-run"]])
def test_dry_run_is_the_default_and_changes_nothing(db, capsys, argv) -> None:
    assert main(argv) == 0
    assert _open(db) == list(SEED_EMAILS)
    assert _password_events(db, ADMIN) == []
    out = capsys.readouterr().out
    assert f"WOULD LOCK: {ADMIN} (admin)" in out and "nothing was changed" in out


def test_yes_locks_the_accounts_and_ends_their_sessions(
    db, capsys, monkeypatch
) -> None:
    passwords = []

    def record(session, user, new_password):
        passwords.append(new_password)
        set_password(session, user, new_password)

    monkeypatch.setattr(module, "set_password", record)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_login_rate_limiter] = lambda: InMemoryRateLimiter()
    login = {"email": ADMIN, "password": DEMO_PASSWORD}
    try:
        with TestClient(app) as api:
            token = api.post("/auth/login", json=login).json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}
            assert api.get("/auth/me", headers=headers).status_code == 200

            assert main(["--yes"]) == 0
            db.expire_all()

            assert api.get("/auth/me", headers=headers).status_code == 401
            assert api.post("/auth/login", json=login).status_code == 401
    finally:
        app.dependency_overrides.clear()

    assert _open(db) == []
    assert len(set(passwords)) == len(SEED_EMAILS)
    captured = capsys.readouterr()
    for email in SEED_EMAILS:
        (event,) = _password_events(db, email)
        assert (event.before, event.after) == (None, None)
    for secret in [*passwords, DEMO_PASSWORD]:
        assert secret not in captured.out + captured.err

    # A second run finds nothing left to do.
    assert main(["--yes"]) == 0
    assert "0 account(s) locked" in capsys.readouterr().out
    assert len(_password_events(db, ADMIN)) == 1


def test_changed_and_other_accounts_are_left_alone(db, capsys) -> None:
    set_password(db, _user(db, ADMIN), "chosen by the team 1")
    # Not a seed account, even with the same password.
    other = User(
        role="client",
        email=f"{uuid.uuid4().hex}@example.com",
        password_hash=hash_password(DEMO_PASSWORD),
    )
    db.add(other)
    db.commit()

    assert main(["--yes"]) == 0
    assert verify_password("chosen by the team 1", _user(db, ADMIN).password_hash)[0]
    assert verify_password(DEMO_PASSWORD, _user(db, other.email).password_hash)[0]
    out = capsys.readouterr().out
    assert "LEFT ALONE" in out and f"{ADMIN} (admin)" in out
    assert other.email not in out


def _verified(db: Session) -> set[str]:
    db.expire_all()
    return set(
        db.scalars(
            select(User.email)
            .join(LawyerProfile, LawyerProfile.user_id == User.id)
            .where(LawyerProfile.verified.is_(True))
        )
    )


def test_yes_unverifies_the_seed_lawyers_and_no_other(db, capsys) -> None:
    seeded = {e for e in _verified(db) if e.endswith("@tawkeel.test")}
    assert len(seeded) == 3
    others = {"real@example.com", f"{uuid.uuid4().hex}@demo.tawkeel.test"}
    for email in others:
        user = User(role="lawyer", email=email, password_hash="x")
        db.add(user)
        db.flush()
        db.add(LawyerProfile(user_id=user.id, verified=True))
    # A new password doesn't make the lawyer real.
    changed = min(seeded)
    set_password(db, _user(db, changed), "chosen by the team 1")
    db.commit()

    assert main([]) == 0
    assert _verified(db) >= seeded | others
    assert f"WOULD UNVERIFY: {changed}" in capsys.readouterr().out

    assert main(["--yes"]) == 0
    assert _verified(db) & (seeded | others) == others
    assert "3 lawyer(s) unverified" in capsys.readouterr().out
    profiles = {
        str(p.id): p
        for p in db.scalars(
            select(LawyerProfile)
            .join(User, LawyerProfile.user_id == User.id)
            .where(User.email.in_(seeded))
        )
    }
    assert {p.verification_status for p in profiles.values()} == {"not_submitted"}

    def events() -> list[str]:
        return [
            event.after["lawyer_profile_id"]
            for event in db.scalars(
                select(AuditEvent).where(
                    AuditEvent.actor_id == SYSTEM_ACTOR_ID,
                    AuditEvent.action == "lawyer.unverified",
                )
            )
            if event.after["lawyer_profile_id"] in profiles
        ]

    assert sorted(events()) == sorted(profiles)
    assert main(["--yes"]) == 0  # a second run finds nothing left to do
    assert "0 lawyer(s) unverified" in capsys.readouterr().out
    assert len(events()) == 3


def test_a_failure_locks_no_account(db, monkeypatch) -> None:
    calls = []

    def fail_on_third(session, user, new_password):
        calls.append(user.email)
        if len(calls) == 3:
            raise RuntimeError("stop")
        set_password(session, user, new_password)

    monkeypatch.setattr(module, "set_password", fail_on_third)
    with pytest.raises(RuntimeError):
        main(["--yes"])
    assert _open(db) == list(SEED_EMAILS)


@pytest.mark.parametrize(
    "url", [None, "not a url", "postgresql://owner:s3cret/pw@host:5432/tawkeel"]
)
def test_a_bad_database_url_is_never_echoed(monkeypatch, capsys, url) -> None:
    if url is None:
        monkeypatch.delenv("DATABASE_URL", raising=False)
    else:
        monkeypatch.setenv("DATABASE_URL", url)

    def refuse(_):
        raise AssertionError("connected")

    monkeypatch.setattr(module, "create_engine", refuse)
    if url and "s3cret" in url:
        # Parsed or not, the password part must not reach the screen.
        try:
            main([])
        except AssertionError:
            pass
    else:
        assert main([]) == 2
    assert "s3cret" not in "".join(capsys.readouterr())
