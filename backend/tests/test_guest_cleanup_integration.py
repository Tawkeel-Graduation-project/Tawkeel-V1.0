"""Guest data cleanup job against PostgreSQL (SCRUM-541)."""

import logging
import os
import uuid
from datetime import timedelta

import pytest
from services.guest.cleanup import cleanup_guest_sessions, due_condition
from services.guest.deletion import delete_guest_session_data
from services.guest.sessions import create_session, hash_value
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, sessionmaker

from app.auth.security import hash_password
from app.db.models import (
    Conversation,
    GuestSession,
    LlmUsage,
    Message,
    RedactionPlaceholder,
    User,
)
from scripts import cleanup_guests

test_db_url = os.environ.get("TEST_DATABASE_URL")
if not test_db_url:
    if os.environ.get("CI"):
        pytest.fail("TEST_DATABASE_URL is required in CI but was not set.")
    pytest.skip(
        "TEST_DATABASE_URL is not set; skipping database integration tests.",
        allow_module_level=True,
    )

IDLE = timedelta(minutes=30)
GRACE = timedelta(minutes=5)


@pytest.fixture(scope="module")
def engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    if "guest_sessions" not in inspect(engine).get_table_names():
        pytest.fail("guest_sessions does not exist; run alembic upgrade head")
    yield engine
    engine.dispose()


@pytest.fixture
def db(engine):
    """A transaction rolled back after the test (commits are savepoints)."""
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
    )
    # Only this test's sessions exist for the job (others are rolled back).
    yield session
    session.close()
    transaction.rollback()
    connection.close()


def _guest(
    db: Session,
    *,
    idle_for: timedelta,
    expires_in: timedelta = timedelta(hours=20),
    chats: int = 1,
) -> GuestSession:
    """A guest session last active ``idle_for`` ago by the database's clock, with
    ``chats`` conversations of two messages and one redaction mapping each.

    In the ``db`` fixture ``now()`` is frozen (one outer transaction), so the
    limits can be tested to the second.
    """
    now = db.scalar(select(func.now()))
    session, token = create_session(
        db, device_id=f"device-{uuid.uuid4().hex}", ttl=timedelta(hours=24)
    )
    session.last_active_at = now - idle_for
    session.expires_at = now + expires_in
    session.created_at = min(session.last_active_at, now - timedelta(hours=1))
    session.token = token  # test-only attribute
    for _ in range(chats):
        conversation = Conversation(guest_session_id=session.id, type="qa")
        db.add(conversation)
        db.flush()
        db.add_all(
            [
                Message(conversation_id=conversation.id, sender="user", content="س"),
                Message(
                    conversation_id=conversation.id, sender="assistant", content="ج"
                ),
                RedactionPlaceholder(
                    scope_type="conversation",
                    scope_id=conversation.id,
                    entity_type="person",
                    placeholder="[شخص_1]",
                    original_value="sealed",
                    lookup_key=uuid.uuid4().hex * 2,
                ),
            ]
        )
    db.commit()
    return session


def _run(db: Session, **kwargs):
    return cleanup_guest_sessions(
        db,
        idle=IDLE,
        grace=GRACE,
        batch_size=kwargs.pop("batch_size", 100),
        **kwargs,
    )


def _exists(db: Session, session_id: uuid.UUID) -> bool:
    return (
        db.scalar(select(GuestSession.id).where(GuestSession.id == session_id))
        is not None
    )


def _data(db: Session, session: GuestSession) -> tuple[int, int, int]:
    """(conversations, messages, redaction mappings) of a session."""
    conversations = select(Conversation.id).where(
        Conversation.guest_session_id == session.id
    )
    count = lambda stmt: db.scalar(select(func.count()).select_from(stmt.subquery()))  # noqa: E731
    return (
        count(conversations),
        count(select(Message.id).where(Message.conversation_id.in_(conversations))),
        count(
            select(RedactionPlaceholder.id).where(
                RedactionPlaceholder.scope_type == "conversation",
                RedactionPlaceholder.scope_id.in_(conversations),
            )
        ),
    )


def test_idle_session_is_deleted_with_all_its_data(db) -> None:
    idle = _guest(db, idle_for=timedelta(hours=2), chats=2)
    conversation_ids = db.scalars(
        select(Conversation.id).where(Conversation.guest_session_id == idle.id)
    ).all()
    assert _data(db, idle) == (2, 4, 2)

    result = _run(db)

    assert (result.sessions, result.conversations, result.messages) == (1, 2, 4)
    assert result.redaction_mappings == 2
    assert result.batches == 1
    assert not _exists(db, idle.id)
    assert not db.scalars(
        select(Message.id).where(Message.conversation_id.in_(conversation_ids))
    ).all()
    assert not db.scalars(
        select(RedactionPlaceholder.id).where(
            RedactionPlaceholder.scope_id.in_(conversation_ids)
        )
    ).all()


def test_active_session_and_its_data_are_untouched(db) -> None:
    active = _guest(db, idle_for=timedelta(minutes=2))
    idle = _guest(db, idle_for=timedelta(hours=1))

    result = _run(db)

    assert result.sessions == 1
    assert not _exists(db, idle.id)
    assert _exists(db, active.id)
    assert _data(db, active) == (1, 2, 1)


def test_session_inside_the_grace_margin_is_untouched(db) -> None:
    # Past the 30-minute idle limit but not past idle + 5 minutes of grace.
    in_grace = _guest(db, idle_for=IDLE + timedelta(minutes=4))
    past_grace = _guest(db, idle_for=IDLE + GRACE + timedelta(seconds=1))

    _run(db)

    assert _exists(db, in_grace.id)
    assert _data(db, in_grace) == (1, 2, 1)
    assert not _exists(db, past_grace.id)


def test_expired_session_is_deleted_only_after_the_grace_margin(db) -> None:
    # Both were active seconds ago, so only the absolute expiry can apply.
    in_grace = _guest(
        db, idle_for=timedelta(seconds=10), expires_in=-timedelta(minutes=1)
    )
    past_grace = _guest(
        db,
        idle_for=timedelta(seconds=10),
        expires_in=-(GRACE + timedelta(minutes=1)),
    )

    result = _run(db)

    assert result.sessions == 1
    assert _exists(db, in_grace.id)
    assert _data(db, in_grace) == (1, 2, 1)
    assert not _exists(db, past_grace.id)


def test_the_database_clock_decides_which_sessions_are_due() -> None:
    sql = str(due_condition(IDLE, GRACE).compile(dialect=postgresql.dialect()))
    assert "expires_at <= now()" in sql
    assert "last_active_at < (now()" in sql


def test_user_conversations_are_never_touched(db) -> None:
    user = User(
        email=f"u-{uuid.uuid4().hex[:8]}@example.com",
        role="client",
        password_hash=hash_password("Password123!"),
    )
    db.add(user)
    db.flush()
    conversation = Conversation(user_id=user.id, type="qa")
    db.add(conversation)
    db.flush()
    db.add(Message(conversation_id=conversation.id, sender="user", content="س"))
    db.add(
        RedactionPlaceholder(
            scope_type="conversation",
            scope_id=conversation.id,
            entity_type="person",
            placeholder="[شخص_1]",
            original_value="sealed",
            lookup_key="u" * 64,
        )
    )
    db.commit()
    _guest(db, idle_for=timedelta(days=2))

    _run(db)

    assert db.get(Conversation, conversation.id) is not None
    assert db.scalars(
        select(Message.id).where(Message.conversation_id == conversation.id)
    ).all()
    assert db.scalars(
        select(RedactionPlaceholder.id).where(
            RedactionPlaceholder.scope_id == conversation.id
        )
    ).all()


def test_usage_rows_are_kept_and_unlinked(db) -> None:
    idle = _guest(db, idle_for=timedelta(hours=3))
    usage = LlmUsage(
        guest_session_id=str(idle.id),
        provider="mock",
        model="m",
        purpose="chat",
        prompt_tokens=1,
        completion_tokens=1,
        total_tokens=2,
        cost_usd_micros=1,
    )
    db.add(usage)
    db.commit()

    result = _run(db)

    assert result.usage_rows_unlinked == 1
    db.refresh(usage)
    assert usage.guest_session_id is None and usage.total_tokens == 2


def test_dry_run_deletes_nothing(db) -> None:
    idle = _guest(db, idle_for=timedelta(hours=2), chats=2)
    active = _guest(db, idle_for=timedelta(minutes=1))

    result = _run(db, dry_run=True)

    assert result.dry_run is True
    assert (result.sessions, result.conversations, result.messages) == (1, 2, 4)
    assert result.redaction_mappings == 2
    assert result.batches == 0
    assert _exists(db, idle.id) and _data(db, idle) == (2, 4, 2)
    assert _exists(db, active.id)


def test_running_twice_is_harmless(db) -> None:
    idle = _guest(db, idle_for=timedelta(hours=2))
    active = _guest(db, idle_for=timedelta(minutes=1))

    first = _run(db)
    second = _run(db)

    assert first.sessions == 1
    assert (second.sessions, second.batches) == (0, 0)
    assert not _exists(db, idle.id)
    assert _exists(db, active.id)


def test_batches_cover_more_rows_than_one_batch(db) -> None:
    due = [_guest(db, idle_for=timedelta(hours=1, minutes=i)).id for i in range(7)]
    active = _guest(db, idle_for=timedelta(minutes=1)).id

    result = _run(db, batch_size=3)

    assert result.sessions == 7
    assert result.batches == 3  # 3 + 3 + 1
    assert not any(_exists(db, session_id) for session_id in due)
    assert _exists(db, active)


def test_an_exact_multiple_of_the_batch_size_stops(db) -> None:
    for i in range(4):
        _guest(db, idle_for=timedelta(hours=1, minutes=i))
    result = _run(db, batch_size=2)
    assert result.sessions == 4
    assert result.batches == 2


# --- two runs at the same time (real connections, committed rows) -----


@pytest.fixture
def committed(engine):
    """Sessions committed for real, so another connection sees them; removed
    afterwards."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    made: list[uuid.UUID] = []

    def make(idle_for: timedelta) -> GuestSession:
        with factory() as db:
            session = _guest(db, idle_for=idle_for)
            made.append(session.id)
            return session

    yield factory, make
    with factory() as db:
        for session_id in made:
            # Not a plain DELETE: redaction mappings have no foreign key, so
            # they would stay behind and break tests that read the whole table.
            delete_guest_session_data(session_id, db)
        db.commit()


def test_concurrent_runs_skip_each_others_rows(committed) -> None:
    factory, make = committed
    first, second = make(timedelta(hours=2)), make(timedelta(hours=3))

    with factory() as holder, factory() as other:
        # Run A holds the first session's row lock (as if mid-batch).
        holder.execute(
            select(GuestSession.id).where(GuestSession.id == first.id).with_for_update()
        ).all()

        # Run B neither waits for nor touches it, and takes the other one.
        result = _run(other)
        assert result.sessions >= 1
        assert other.get(GuestSession, second.id) is None
        assert (
            other.scalar(select(GuestSession.id).where(GuestSession.id == first.id))
            == first.id
        )

        holder.rollback()  # A finishes without deleting.

    with factory() as later:
        _run(later)
        assert later.get(GuestSession, first.id) is None


# --- the command -----


def test_command_dry_run_reports_counts_only(committed, caplog) -> None:
    factory, make = committed
    session = make(timedelta(hours=2))

    with caplog.at_level(logging.INFO, logger="services.guest.cleanup"):
        code = cleanup_guests.run(["--dry-run"], session_factory=factory)

    assert code == 0
    with factory() as db:
        assert db.get(GuestSession, session.id) is not None
    [line] = [
        r.getMessage() for r in caplog.records if "Guest cleanup" in r.getMessage()
    ]
    assert line.startswith("Guest cleanup dry run:")
    assert "sessions=" in line and "messages=" in line and "duration_ms=" in line
    assert str(session.id) not in caplog.text
    assert hash_value(session.token) not in caplog.text
    assert session.token not in caplog.text


def test_command_deletes_and_exits_zero(committed, caplog) -> None:
    factory, make = committed
    session = make(timedelta(hours=2))

    with caplog.at_level(logging.INFO, logger="services.guest.cleanup"):
        code = cleanup_guests.run([], session_factory=factory)

    assert code == 0
    with factory() as db:
        assert db.get(GuestSession, session.id) is None
    assert "Guest cleanup done:" in caplog.text
    assert str(session.id) not in caplog.text


def test_command_exits_one_on_failure_without_details(
    committed, caplog, monkeypatch
) -> None:
    factory, _make = committed
    secret = f"session {uuid.uuid4()} text"

    def boom(*_args, **_kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(cleanup_guests, "cleanup_guest_sessions", boom)
    with caplog.at_level(logging.ERROR, logger="services.guest.cleanup"):
        code = cleanup_guests.run([], session_factory=factory)

    assert code == 1
    assert "Guest cleanup failed" in caplog.text and "RuntimeError" in caplog.text
    assert secret not in caplog.text


def test_command_rejects_a_bad_batch_size(committed) -> None:
    factory, _make = committed
    assert cleanup_guests.run(["--batch-size", "0"], session_factory=factory) == 1
