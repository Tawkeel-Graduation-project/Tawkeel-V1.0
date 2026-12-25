"""Refresh tokens with rotation against PostgreSQL (SCRUM-567).

Time-dependent rules are tested by moving a stored token's dates back, so the
endpoint itself always runs on the real clock.
"""

import os
import threading
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from services.accounts.service import set_password
from services.security.deletion import delete_user_personal_data
from sqlalchemy import create_engine, delete, inspect, select, text
from sqlalchemy.orm import Session

from app.auth import refresh_tokens
from app.auth.ai_rate_limit import AIRateLimiter
from app.auth.email_tokens import RESET_PASSWORD, hash_token, issue_token, utc_now
from app.auth.rate_limit import InMemoryRateLimiter, get_login_rate_limiter
from app.auth.refresh_tokens import (
    get_refresh_failure_limiter,
    get_refresh_family_limiter,
)
from app.auth.schemas import UserLogin
from app.auth.security import (
    clear_revoked_tokens,
    create_access_token,
    decode_access_token,
    hash_password,
)
from app.auth.service import authenticate_user
from app.core.config import get_settings
from app.db.models import AuditEvent, RefreshToken, User
from app.db.session import get_db
from app.main import app

if not os.environ.get("TEST_DATABASE_URL"):
    if os.environ.get("CI"):
        pytest.fail("TEST_DATABASE_URL is required in CI but was not set.")
    pytest.skip(
        "TEST_DATABASE_URL is not set; skipping database integration tests.",
        allow_module_level=True,
    )

PASSWORD = "OldPassword123!"
NEW_PASSWORD = "NewPassword456!"
REUSED = "auth.refresh_token_reused"
GRACE_USED = "auth.refresh_grace_used"
MIGRATION = next(
    (Path(__file__).parents[1] / "alembic" / "versions").glob("e7c4a9d2b516_*.py")
)


@pytest.fixture(scope="module")
def engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    if "refresh_tokens" not in inspect(engine).get_table_names():
        pytest.fail("refresh_tokens does not exist; run alembic upgrade head")
    yield engine
    engine.dispose()


@pytest.fixture
def db(engine):
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
        autoflush=False,  # as in the app
    )
    yield session
    session.close()
    transaction.rollback()
    connection.close()


@pytest.fixture
def client(db):
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_login_rate_limiter] = lambda: InMemoryRateLimiter()
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
    for dependency in (get_db, get_login_rate_limiter, get_settings):
        app.dependency_overrides.pop(dependency, None)


def _new_user(session: Session) -> User:
    user = User(
        email=f"user-{uuid.uuid4().hex[:12]}@example.com",
        full_name="مستخدم تجريبي",
        role="client",
        password_hash=hash_password(PASSWORD),
    )
    session.add(user)
    session.commit()
    return user


@pytest.fixture
def user(db) -> User:
    return _new_user(db)


def _login(client, user: User, password: str = PASSWORD) -> dict:
    resp = client.post("/auth/login", json={"email": user.email, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _refresh(client, raw: str):
    return client.post("/auth/refresh", json={"refresh_token": raw})


def _rotated(client, raw: str) -> str:
    resp = _refresh(client, raw)
    assert resp.status_code == 200, resp.text
    return resp.json()["refresh_token"]


def _auth(tokens: dict) -> dict:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def _row(db, raw: str) -> RefreshToken:
    return db.scalar(
        select(RefreshToken)
        .where(RefreshToken.token_hash == hash_token(raw))
        .execution_options(populate_existing=True)
    )


def _age(db, raw: str, column: str, **by) -> None:
    """Move one stored date of a token into the past."""
    row = _row(db, raw)
    setattr(row, column, getattr(row, column) - timedelta(**by))
    db.commit()


def _reuse_events(
    session: Session, user: User, action: str = REUSED
) -> list[AuditEvent]:
    return list(
        session.scalars(
            select(AuditEvent).where(
                AuditEvent.actor_id == user.id, AuditEvent.action == action
            )
        )
    )


def _live(session: Session, user: User) -> list[RefreshToken]:
    return list(
        session.scalars(
            select(RefreshToken)
            .where(
                RefreshToken.user_id == user.id,
                RefreshToken.used_at.is_(None),
                RefreshToken.revoked_at.is_(None),
            )
            .execution_options(populate_existing=True)
        )
    )


def _assert_refused(resp) -> None:
    assert resp.status_code == 401
    assert resp.json()["detail"]["code"] == "invalid_refresh_token"
    assert resp.headers["cache-control"] == "no-store"


# --- login and rotation --------------------------------------------------------------


def test_login_returns_both_tokens_and_stores_only_the_hash(client, db, user) -> None:
    tokens = _login(client, user)

    assert tokens["expires_in"] == 1800
    assert tokens["refresh_expires_in"] == 14 * 86400
    assert client.get("/auth/me", headers=_auth(tokens)).status_code == 200
    row = _row(db, tokens["refresh_token"])
    assert row.user_id == user.id
    assert row.used_at is None and row.revoked_at is None
    stored = [str(getattr(row, c.key)) for c in RefreshToken.__table__.columns]
    assert tokens["refresh_token"] not in stored
    assert decode_access_token(tokens["access_token"])["sid"] == str(row.family_id)


def test_refresh_rotates_and_stays_in_the_family(client, db, user) -> None:
    first = _login(client, user)
    resp = _refresh(client, first["refresh_token"])

    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    second = resp.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert second["access_token"] != first["access_token"]
    assert client.get("/auth/me", headers=_auth(second)).status_code == 200
    old, new = (_row(db, t["refresh_token"]) for t in (first, second))
    assert old.used_at is not None and old.replaced_by_id == new.id
    assert new.family_id == old.family_id
    assert new.family_started_at == old.family_started_at
    assert new.used_at is None
    # The new one works in turn.
    _rotated(client, second["refresh_token"])


def test_the_same_401_for_every_bad_token(client, db, user) -> None:
    raw = _login(client, user)["refresh_token"]
    used = _login(client, user)["refresh_token"]
    _rotated(client, used)
    expired = _login(client, user)["refresh_token"]
    _age(db, expired, "expires_at", days=14)
    revoked = _login(client, user)
    client.post("/auth/logout", headers=_auth(revoked))
    tampered = raw[:-1] + ("A" if raw[-1] != "A" else "B")

    bodies = set()
    for bad in ("unknown", tampered, used, expired, revoked["refresh_token"]):
        resp = _refresh(client, bad)
        _assert_refused(resp)
        bodies.add(resp.text)
    assert len(bodies) == 1


def test_a_refresh_token_is_not_an_access_token_or_the_reverse(client, user) -> None:
    tokens = _login(client, user)
    headers = {"Authorization": f"Bearer {tokens['refresh_token']}"}
    assert client.get("/auth/me", headers=headers).status_code == 401
    _assert_refused(_refresh(client, tokens["access_token"]))


def test_body_is_strict_and_errors_do_not_echo_the_token(client, user) -> None:
    raw = _login(client, user)["refresh_token"]
    for body in (
        {"refresh_token": raw, "extra": 1},
        {"refresh_token": ""},
        {"refresh_token": raw * 20},
        {},
    ):
        resp = client.post("/auth/refresh", json=body)
        assert resp.status_code == 422
        assert raw not in resp.text
    _rotated(client, raw)  # none of them used it up


# --- reuse detection and the grace window ---------------------------------------------


def test_reuse_after_the_grace_window_revokes_the_family_once(client, db, user) -> None:
    other_device = _login(client, user)["refresh_token"]
    first = _login(client, user)["refresh_token"]
    second = _rotated(client, first)
    _age(db, first, "used_at", seconds=31)

    _assert_refused(_refresh(client, first))

    assert _row(db, first).revoked_at is not None
    assert _row(db, second).revoked_at is not None
    _assert_refused(_refresh(client, second))
    _assert_refused(_refresh(client, first))
    [event] = _reuse_events(db, user)  # once, whatever is replayed later
    assert event.before is None
    row = _row(db, first)
    assert event.after == {"family_id": str(row.family_id), "token_id": str(row.id)}
    # Another login is another family.
    _rotated(client, other_device)


def test_reuse_ends_the_access_tokens_of_that_session_only(client, db, user) -> None:
    other_device = _login(client, user)
    first = _login(client, user)
    second = _refresh(client, first["refresh_token"]).json()
    _age(db, first["refresh_token"], "used_at", seconds=31)
    for tokens in (first, second):
        assert client.get("/auth/me", headers=_auth(tokens)).status_code == 200

    _assert_refused(_refresh(client, first["refresh_token"]))

    for tokens in (first, second):
        resp = client.get("/auth/me", headers=_auth(tokens))
        assert resp.status_code == 401
        assert resp.json()["detail"] == "Could not validate credentials"
    assert client.get("/auth/me", headers=_auth(other_device)).status_code == 200


def test_reuse_within_the_grace_window_keeps_the_family(client, db, user) -> None:
    first = _login(client, user)["refresh_token"]
    second = _rotated(client, first)
    _age(db, first, "used_at", seconds=25)

    _assert_refused(_refresh(client, first))  # still no token for the caller

    assert _reuse_events(db, user) == []
    [event] = _reuse_events(db, user, GRACE_USED)
    assert event.before is None
    row = _row(db, first)
    assert event.after == {"family_id": str(row.family_id), "token_id": str(row.id)}
    assert _row(db, second).revoked_at is None
    _rotated(client, second)


def test_reuse_within_the_window_is_strict_once_the_replacement_was_used(
    client, db, user
) -> None:
    first = _login(client, user)["refresh_token"]
    third = _rotated(client, _rotated(client, first))

    _assert_refused(_refresh(client, first))

    assert len(_reuse_events(db, user)) == 1
    assert _reuse_events(db, user, GRACE_USED) == []
    _assert_refused(_refresh(client, third))


def test_grace_of_zero_is_always_strict(client, db, user) -> None:
    strict = get_settings().model_copy(update={"refresh_reuse_grace_seconds": 0})
    app.dependency_overrides[get_settings] = lambda: strict
    first = _login(client, user)["refresh_token"]
    second = _rotated(client, first)
    _assert_refused(_refresh(client, first))
    _assert_refused(_refresh(client, second))
    assert len(_reuse_events(db, user)) == 1


# --- lifetimes -----------------------------------------------------------------------


def test_expired_token_is_refused(client, db, user) -> None:
    raw = _login(client, user)["refresh_token"]
    _age(db, raw, "expires_at", days=14)
    _assert_refused(_refresh(client, raw))
    assert _row(db, raw).used_at is None


def test_rotation_never_extends_past_the_family_maximum(client, db, user) -> None:
    raw = _login(client, user)["refresh_token"]
    _age(db, raw, "family_started_at", days=29)
    started = _row(db, raw).family_started_at

    resp = _refresh(client, raw)

    # One day left of the 30, not another 14.
    assert resp.status_code == 200
    assert 86400 - 60 < resp.json()["refresh_expires_in"] <= 86400
    new = _row(db, resp.json()["refresh_token"])
    assert new.family_started_at == started
    assert new.expires_at == started + timedelta(days=30)


def test_refresh_is_refused_after_the_family_maximum(client, db, user) -> None:
    raw = _rotated(client, _login(client, user)["refresh_token"])
    # The token's own expiry is still ahead: only the family's age refuses it.
    _age(db, raw, "family_started_at", days=30)
    assert _row(db, raw).expires_at > utc_now()

    _assert_refused(_refresh(client, raw))

    assert _reuse_events(db, user) == []
    _rotated(client, _login(client, user)["refresh_token"])  # signing in again works


def test_login_deletes_the_users_expired_tokens(client, db, user) -> None:
    old = _login(client, user)["refresh_token"]
    kept = _login(client, user)["refresh_token"]
    _age(db, old, "expires_at", days=15)
    _login(client, user)
    assert _row(db, old) is None
    assert _row(db, kept) is not None


# --- revocation ----------------------------------------------------------------------


def test_logout_revokes_only_the_current_family(client, db, user) -> None:
    laptop, phone = _login(client, user), _login(client, user)
    latest = _refresh(client, laptop["refresh_token"]).json()

    assert client.post("/auth/logout", headers=_auth(latest)).status_code == 204

    assert client.get("/auth/me", headers=_auth(latest)).status_code == 401
    _assert_refused(_refresh(client, latest["refresh_token"]))
    _assert_refused(_refresh(client, laptop["refresh_token"]))
    assert _reuse_events(db, user) == []
    _rotated(client, phone["refresh_token"])


def test_logout_ends_every_access_token_of_the_session_in_every_worker(
    client, db, user
) -> None:
    laptop, phone = _login(client, user), _login(client, user)
    latest = _refresh(client, laptop["refresh_token"]).json()

    assert client.post("/auth/logout", headers=_auth(latest)).status_code == 204
    clear_revoked_tokens()  # another worker, or a restart: no in-memory list

    for tokens in (laptop, latest):
        assert client.get("/auth/me", headers=_auth(tokens)).status_code == 401
    assert client.get("/auth/me", headers=_auth(phone)).status_code == 200


def test_a_login_does_not_forget_a_revoked_family_too_early(client, db, user) -> None:
    """The family's rows are what makes its access tokens invalid."""
    tokens = _login(client, user)
    client.post("/auth/logout", headers=_auth(tokens))
    clear_revoked_tokens()
    _age(db, tokens["refresh_token"], "expires_at", days=14, minutes=5)  # expired

    _login(client, user)

    assert client.get("/auth/me", headers=_auth(tokens)).status_code == 401
    _age(db, tokens["refresh_token"], "expires_at", minutes=26)  # 30 since expiry
    _login(client, user)
    assert _row(db, tokens["refresh_token"]) is None


def test_the_revoked_family_lookup_uses_its_index(db) -> None:
    db.execute(text("SET LOCAL enable_seqscan = off"))
    plan = "\n".join(
        db.scalars(
            text(
                "EXPLAIN SELECT id FROM refresh_tokens"
                " WHERE family_id = :family AND revoked_at IS NOT NULL LIMIT 1"
            ),
            {"family": uuid.uuid4()},
        )
    )
    assert "ix_refresh_tokens_revoked_family_id" in plan


def test_logout_with_an_access_token_from_before_refresh_tokens(client, user) -> None:
    legacy = {"access_token": create_access_token(str(user.id))}
    session = _login(client, user)
    assert client.post("/auth/logout", headers=_auth(legacy)).status_code == 204
    assert client.get("/auth/me", headers=_auth(legacy)).status_code == 401
    _rotated(client, session["refresh_token"])


def test_password_change_revokes_all_and_returns_a_new_pair(client, db, user) -> None:
    phone, laptop = _login(client, user), _login(client, user)
    resp = client.post(
        "/me/password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=_auth(laptop),
    )
    assert resp.status_code == 200, resp.text

    for old in (phone, laptop):
        _assert_refused(_refresh(client, old["refresh_token"]))
    renewed = _refresh(client, resp.json()["refresh_token"])
    assert renewed.status_code == 200
    # The refreshed access token carries the new password stamp.
    assert client.get("/auth/me", headers=_auth(renewed.json())).status_code == 200


def test_password_reset_revokes_all(client, db, user) -> None:
    sessions = [_login(client, user) for _ in range(2)]
    emailed = issue_token(db, user, RESET_PASSWORD, timedelta(minutes=30))
    db.commit()
    resp = client.post(
        "/auth/reset-password",
        json={"token": emailed, "new_password": NEW_PASSWORD},
    )
    assert resp.status_code == 200
    for old in sessions:
        _assert_refused(_refresh(client, old["refresh_token"]))
    assert _live(db, user) == []


def test_deleting_the_account_deletes_the_tokens(client, db, user) -> None:
    raw = _login(client, user)["refresh_token"]
    raw = _rotated(client, raw)
    result = delete_user_personal_data(db, user_id=user.id)
    db.commit()
    assert result.counts["refresh_tokens"] == 2
    assert _row(db, raw) is None
    _assert_refused(_refresh(client, raw))


def test_a_deleted_user_cannot_refresh_even_with_a_stored_token(
    client, db, user
) -> None:
    raw = _login(client, user)["refresh_token"]
    user.deleted_at = utc_now().replace(tzinfo=None)
    db.commit()
    _assert_refused(_refresh(client, raw))
    assert _row(db, raw).used_at is None


# --- rate limit ----------------------------------------------------------------------


@pytest.fixture
def limits(client):
    """Small limits: 2 refused refreshes per IP, 3 successful ones per family."""
    clock = [1000.0]
    failures, family = (
        AIRateLimiter(max_requests=n, window_seconds=900, clock=lambda: clock[0])
        for n in (2, 3)
    )
    app.dependency_overrides[get_refresh_failure_limiter] = lambda: failures
    app.dependency_overrides[get_refresh_family_limiter] = lambda: family
    yield clock
    for dependency in (get_refresh_failure_limiter, get_refresh_family_limiter):
        app.dependency_overrides.pop(dependency, None)


def _assert_limited(resp) -> None:
    assert resp.status_code == 429
    assert resp.json()["detail"]["code"] == "rate_limited"
    assert 1 <= int(resp.headers["retry-after"]) <= 900
    assert resp.headers["cache-control"] == "no-store"


def test_only_refused_refreshes_count_against_the_ip(client, db, user, limits) -> None:
    # Many users behind one address: far more successes than either limit.
    for _ in range(4):
        raw = _login(client, user)["refresh_token"]
        for _ in range(2):
            raw = _rotated(client, raw)
    for _ in range(2):
        _assert_refused(_refresh(client, "unknown"))

    _assert_limited(_refresh(client, "unknown"))
    _assert_limited(_refresh(client, raw))
    assert _row(db, raw).used_at is None  # not used up
    limits[0] += 900
    _rotated(client, raw)


def test_successful_refreshes_are_limited_per_family(client, db, user, limits) -> None:
    busy = _login(client, user)["refresh_token"]
    other = _login(client, user)["refresh_token"]
    for _ in range(3):
        busy = _rotated(client, busy)

    for _ in range(3):  # a 429 is not a failure: the IP limit (2) stays clear
        _assert_limited(_refresh(client, busy))

    row = _row(db, busy)
    assert row.used_at is None and row.revoked_at is None
    _rotated(client, other)  # same IP and user, another session
    limits[0] += 900
    _rotated(client, busy)


def test_reuse_is_still_detected_when_the_family_is_limited(
    client, db, user, limits
) -> None:
    first = _login(client, user)["refresh_token"]
    latest = first
    for _ in range(3):
        latest = _rotated(client, latest)

    _assert_refused(_refresh(client, first))

    assert len(_reuse_events(db, user)) == 1
    assert _row(db, latest).revoked_at is not None


def test_default_limits() -> None:
    failures, family = get_refresh_failure_limiter(), get_refresh_family_limiter()
    assert (failures.max_requests, failures.window_seconds) == (60, 900)
    assert (family.max_requests, family.window_seconds) == (10, 900)


# --- concurrency (real transactions, committed and cleaned up) -----------------------


@pytest.fixture
def committed_user(engine):
    with Session(engine, expire_on_commit=False) as session:
        user = _new_user(session)
    yield user
    with Session(engine) as session:
        session.execute(delete(RefreshToken).where(RefreshToken.user_id == user.id))
        session.execute(delete(AuditEvent).where(AuditEvent.actor_id == user.id))
        session.execute(delete(User).where(User.id == user.id))
        session.commit()


def _start(engine, user: User) -> str:
    with Session(engine, expire_on_commit=False) as session:
        issued = refresh_tokens.start_family(
            session, session.get(User, user.id), get_settings()
        )
        session.commit()
        return issued.raw_token


def _run_together(*workers) -> None:
    barrier = threading.Barrier(len(workers))
    errors = []

    def run(worker) -> None:
        try:
            barrier.wait(timeout=10)
            worker()
        except Exception as exc:  # reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(w,)) for w in workers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(t.is_alive() for t in threads)
    assert errors == []


@pytest.mark.parametrize("grace", [30, 0])
def test_two_refreshes_at_once_only_one_succeeds(engine, committed_user, grace) -> None:
    settings = get_settings().model_copy(update={"refresh_reuse_grace_seconds": grace})
    raw = _start(engine, committed_user)
    results = []

    def refresh() -> None:
        with Session(engine, expire_on_commit=False) as session:
            results.append(refresh_tokens.rotate(session, raw, settings))

    _run_together(refresh, refresh)

    [winner] = [r for r in results if r is not None]
    assert len(results) == 2
    with Session(engine, expire_on_commit=False) as session:
        events = _reuse_events(session, committed_user)
        renewed = refresh_tokens.rotate(session, winner.raw_token, settings)
    # In the window the session survives the race; without one it is revoked.
    assert (renewed is not None) == (grace > 0)
    assert len(events) == (0 if grace else 1)


def test_refresh_racing_a_password_change_leaves_no_token(
    engine, committed_user
) -> None:
    settings = get_settings()
    for attempt in range(5):  # either one may win; the end state is the same
        raw = _start(engine, committed_user)

        def refresh(raw=raw) -> None:
            with Session(engine, expire_on_commit=False) as session:
                refresh_tokens.rotate(session, raw, settings)

        def change(attempt=attempt) -> None:
            with Session(engine, autoflush=False) as session:
                user = session.get(User, committed_user.id)
                set_password(session, user, f"{NEW_PASSWORD}{attempt}")
                session.commit()

        _run_together(refresh, change)
        with Session(engine) as session:
            assert _live(session, committed_user) == []


def test_login_overtaken_by_a_password_change_gets_no_token(
    engine, committed_user
) -> None:
    with Session(engine, expire_on_commit=False) as login:
        user = authenticate_user(
            login, UserLogin(email=committed_user.email, password=PASSWORD)
        )
        with Session(engine) as other:
            set_password(other, other.get(User, user.id), NEW_PASSWORD)
            other.commit()
        assert refresh_tokens.start_family(login, user, get_settings()) is None
        login.rollback()
        assert _live(login, committed_user) == []


# --- migration -----------------------------------------------------------------------


def test_migration_round_trip(db) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("refresh_migration", MIGRATION)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    connection = db.connection()

    with Operations.context(MigrationContext.configure(connection)):
        migration.downgrade()
        assert "refresh_tokens" not in inspect(connection).get_table_names()
        migration.upgrade()
    columns = {c["name"] for c in inspect(connection).get_columns("refresh_tokens")}
    assert columns == {c.key for c in RefreshToken.__table__.columns}
