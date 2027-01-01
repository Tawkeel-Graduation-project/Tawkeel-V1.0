"""Guest data cleanup job against PostgreSQL (SCRUM-541).

The job deletes every due session it can see, including rows other test modules
committed. So it only ever runs inside a transaction that is rolled back
(``db`` or ``job_sessions``), and tests assert on their own session ids, never
on a run's totals.
"""

import logging
import os
import uuid
from datetime import timedelta

import pytest
from services.guest import cleanup
from services.guest.cleanup import (
    cleanup_guest_sessions,
    due_condition,
    orphan_condition,
)
from services.guest.deletion import delete_guest_session_data
from services.guest.sessions import (
    create_session,
    find_active_session,
    hash_value,
    touch,
)
from sqlalchemy import create_engine, event, func, inspect, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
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
def committed(engine):
    """Make sessions committed for real, so another connection sees them; only
    these are removed afterwards."""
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


@pytest.fixture
def job_sessions(engine, committed):
    """A session factory for the job: its commits are savepoints in one
    transaction that is rolled back, so nothing it deletes is really gone.
    (Uses ``committed`` so that this rolls back, and unlocks, first.)"""
    connection = engine.connect()
    transaction = connection.begin()
    yield sessionmaker(
        bind=connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
    )
    transaction.rollback()
    connection.close()


@pytest.fixture
def db(job_sessions):
    """One session in the rolled-back transaction."""
    with job_sessions() as session:
        yield session


@pytest.fixture
def deleted(monkeypatch) -> dict[uuid.UUID, dict[str, int]]:
    """What the job deleted, per session id."""
    record: dict[uuid.UUID, dict[str, int]] = {}

    def recording(session_id, db):
        record[session_id] = delete_guest_session_data(session_id, db)
        return record[session_id]

    monkeypatch.setattr(cleanup, "delete_guest_session_data", recording)
    return record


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
    # Detached: the job's rollbacks would expire it, and its row may be gone.
    db.expunge(session)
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


def test_idle_session_is_deleted_with_all_its_data(db, deleted) -> None:
    idle = _guest(db, idle_for=timedelta(hours=2), chats=2)
    conversation_ids = db.scalars(
        select(Conversation.id).where(Conversation.guest_session_id == idle.id)
    ).all()
    assert _data(db, idle) == (2, 4, 2)

    result = _run(db)

    assert deleted[idle.id] == {
        "guest_sessions": 1,
        "conversations": 2,
        "messages": 4,
        "redaction_placeholders": 2,
        "llm_usage_unlinked": 0,
        "credit_accounts_unlinked": 0,
    }
    # The run's totals are the sum of what each session's deletion reported.
    assert result.sessions == len(deleted)
    assert result.messages == sum(c["messages"] for c in deleted.values())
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

    _run(db)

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

    _run(db)

    assert _exists(db, in_grace.id)
    assert _data(db, in_grace) == (1, 2, 1)
    assert not _exists(db, past_grace.id)


def test_the_database_clock_decides_which_sessions_are_due() -> None:
    sql = str(due_condition(IDLE, GRACE).compile(dialect=postgresql.dialect()))
    assert "expires_at <= now()" in sql
    assert "last_active_at < (now()" in sql


def test_the_app_clock_is_never_used(db) -> None:
    # now() is frozen in this transaction, so equality shows whose clock it is.
    now = db.scalar(select(func.now()))
    session, token = create_session(
        db, device_id=f"device-{uuid.uuid4().hex}", ttl=timedelta(hours=24)
    )
    db.commit()
    assert (session.created_at, session.last_active_at) == (now, now)
    assert session.expires_at == now + timedelta(hours=24)

    # At the idle limit it has ended; a second before, it is active.
    session.last_active_at = now - IDLE
    db.commit()
    assert find_active_session(db, token, idle=IDLE) is None
    session.last_active_at = now - IDLE + timedelta(seconds=1)
    db.commit()
    assert find_active_session(db, token, idle=IDLE) is session

    assert touch(db, session) is True
    assert session.last_active_at == now
    assert touch(db, session) is False  # written less than a minute ago

    session.expires_at = now
    db.commit()
    assert find_active_session(db, token, idle=IDLE) is None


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


def test_usage_rows_are_kept_and_unlinked(db, deleted) -> None:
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

    _run(db)

    assert deleted[idle.id]["llm_usage_unlinked"] == 1
    db.refresh(usage)
    assert usage.guest_session_id is None and usage.total_tokens == 2


def test_dry_run_deletes_nothing(db, deleted) -> None:
    idle = _guest(db, idle_for=timedelta(hours=2), chats=2)
    active = _guest(db, idle_for=timedelta(minutes=1))

    result = _run(db, dry_run=True)

    assert result.dry_run is True
    assert deleted == {}
    assert _exists(db, idle.id) and _data(db, idle) == (2, 4, 2)
    assert _exists(db, active.id)


def test_dry_run_counts_what_is_due(db) -> None:
    idle = _guest(db, idle_for=timedelta(hours=2), chats=2)
    active = _guest(db, idle_for=timedelta(minutes=1))
    due = due_condition(IDLE, GRACE)

    orphans = orphan_condition(GRACE)

    mine = cleanup._preview(db, due & (GuestSession.id == idle.id), orphans)
    other = cleanup._preview(db, due & (GuestSession.id == active.id), orphans)

    assert (mine.sessions, mine.conversations, mine.messages) == (1, 2, 4)
    assert mine.redaction_mappings == 2
    assert (other.sessions, other.conversations, other.messages) == (0, 0, 0)


def test_running_twice_is_harmless(db, deleted) -> None:
    idle = _guest(db, idle_for=timedelta(hours=2))
    active = _guest(db, idle_for=timedelta(minutes=1))

    _run(db)
    assert idle.id in deleted
    deleted.clear()
    _run(db)

    assert idle.id not in deleted
    assert not _exists(db, idle.id)
    assert _exists(db, active.id)


@pytest.mark.parametrize("batch_size", [1, 3, 6, 100])
def test_every_due_session_is_deleted_for_any_batch_size(
    db, deleted, batch_size: int
) -> None:
    due = {_guest(db, idle_for=timedelta(hours=1, minutes=i)).id for i in range(6)}
    active = _guest(db, idle_for=timedelta(minutes=1)).id

    _run(db, batch_size=batch_size)

    assert due <= deleted.keys()
    assert not any(_exists(db, session_id) for session_id in due)
    assert _exists(db, active)


# --- one session's failure (each has its own transaction) -----


def _fail_for(monkeypatch, session_id: uuid.UUID, sqlstate: str) -> None:
    """PostgreSQL itself raises ``sqlstate`` after this session's data is
    deleted, so the transaction is really aborted."""

    def failing(current, db):
        counts = delete_guest_session_data(current, db)
        if current == session_id:
            db.execute(
                text(
                    "DO $$ BEGIN RAISE EXCEPTION 'secret-detail' "
                    f"USING ERRCODE = '{sqlstate}'; END $$"
                )
            )
        return counts

    monkeypatch.setattr(cleanup, "delete_guest_session_data", failing)


@pytest.mark.parametrize(
    ("sqlstate", "error"),
    [("40P01", "DeadlockDetected"), ("40001", "SerializationFailure")],
)
def test_a_deadlock_skips_one_session_and_the_run_continues(
    db, monkeypatch, caplog, sqlstate: str, error: str
) -> None:
    before = _guest(db, idle_for=timedelta(hours=4))  # oldest first
    victim = _guest(db, idle_for=timedelta(hours=3))
    after = _guest(db, idle_for=timedelta(hours=2))
    _fail_for(monkeypatch, victim.id, sqlstate)

    with caplog.at_level(logging.WARNING, logger="services.guest.cleanup"):
        result = _run(db)

    assert result.failed == 1  # only the victim can fail
    assert not _exists(db, before.id)  # not undone by the victim's rollback
    assert _exists(db, victim.id) and _data(db, victim) == (1, 2, 1)
    assert not _exists(db, after.id)
    assert error in caplog.text
    assert "secret-detail" not in caplog.text
    assert str(victim.id) not in caplog.text

    # The next run gets it.
    monkeypatch.setattr(cleanup, "delete_guest_session_data", delete_guest_session_data)
    _run(db)
    assert not _exists(db, victim.id)


def test_any_other_database_error_stops_the_run(db, monkeypatch) -> None:
    before = _guest(db, idle_for=timedelta(hours=4))
    victim = _guest(db, idle_for=timedelta(hours=3))
    _fail_for(monkeypatch, victim.id, "53100")  # disk_full

    with pytest.raises(OperationalError):
        _run(db)

    assert not _exists(db, before.id)
    assert _exists(db, victim.id)


# --- other connections (committed rows) -----


def test_concurrent_runs_skip_each_others_rows(committed, job_sessions) -> None:
    factory, make = committed
    first, second = make(timedelta(hours=2)), make(timedelta(hours=3))

    with factory() as holder, job_sessions() as job:
        # Run A holds the first session's row lock (as if deleting it).
        holder.execute(
            select(GuestSession.id).where(GuestSession.id == first.id).with_for_update()
        ).all()

        # Run B neither waits for nor touches it, and takes the other one.
        _run(job)
        assert not _exists(job, second.id)
        assert _exists(job, first.id)

        holder.rollback()  # A finishes without deleting.
        _run(job)
        assert not _exists(job, first.id)


def test_a_mapping_stored_during_the_delete_does_not_survive(
    committed, job_sessions
) -> None:
    """An answer still in progress stores its mapping on its own connection,
    after the job deleted the mappings and before it deletes the session."""
    factory, make = committed
    session = make(timedelta(hours=2))
    late_id = uuid.uuid4()

    with factory() as answer, job_sessions() as job:
        conversation_id = job.scalar(
            select(Conversation.id).where(Conversation.guest_session_id == session.id)
        )

        @event.listens_for(job, "do_orm_execute")
        def before_session_delete(state) -> None:
            if not (state.is_delete and state.bind_mapper.class_ is GuestSession):
                return
            # The chats are locked: nothing can move or change them now.
            with pytest.raises(OperationalError, match="could not obtain lock"):
                answer.execute(
                    select(Conversation.id)
                    .where(Conversation.id == conversation_id)
                    .with_for_update(nowait=True)
                )
            answer.rollback()
            answer.add(
                RedactionPlaceholder(
                    id=late_id,
                    scope_type="conversation",
                    scope_id=conversation_id,
                    entity_type="person",
                    placeholder="[شخص_2]",
                    original_value="sealed",
                    lookup_key=uuid.uuid4().hex * 2,
                )
            )
            answer.commit()

        counts = delete_guest_session_data(session.id, job)
        job.commit()

        assert answer.get(RedactionPlaceholder, late_id) is not None  # was stored
        assert counts["redaction_placeholders"] == 2
        assert not job.scalars(
            select(RedactionPlaceholder.id).where(
                RedactionPlaceholder.scope_id == conversation_id
            )
        ).all()


# --- mappings without a conversation -----


def _mapping(
    db: Session, scope_id: uuid.UUID, *, age: timedelta, scope_type="conversation"
) -> uuid.UUID:
    """A mapping stored ``age`` ago, in UTC like the app's connections write it."""
    now_utc = db.scalar(select(func.timezone("UTC", func.now())))
    row = RedactionPlaceholder(
        scope_type=scope_type,
        scope_id=scope_id,
        entity_type="person",
        placeholder=f"[شخص_{uuid.uuid4().int % 10**9}]",
        original_value="sealed",
        lookup_key=uuid.uuid4().hex * 2,
        created_at=now_utc - age,
    )
    db.add(row)
    db.commit()
    return row.id


def _kept(db: Session, *mapping_ids: uuid.UUID) -> set[uuid.UUID]:
    return set(
        db.scalars(
            select(RedactionPlaceholder.id).where(
                RedactionPlaceholder.id.in_(mapping_ids)
            )
        )
    )


OLD = GRACE + timedelta(seconds=1)


def test_a_mapping_stored_after_the_chat_was_deleted_goes_on_a_later_run(db) -> None:
    guest = _guest(db, idle_for=timedelta(hours=2))
    conversation_id = db.scalar(
        select(Conversation.id).where(Conversation.guest_session_id == guest.id)
    )
    _run(db)
    assert not _exists(db, guest.id)
    late = _mapping(db, conversation_id, age=timedelta(0))

    _run(db)
    assert _kept(db, late) == {late}  # inside the grace margin

    db.get(RedactionPlaceholder, late).created_at -= OLD
    db.commit()
    result = _run(db)
    assert _kept(db, late) == set()
    assert result.orphan_mappings >= 1


# The job's connection uses the server's zone; created_at is always UTC.
@pytest.mark.parametrize("zone", ["UTC", "Africa/Cairo", "America/New_York"])
def test_only_old_mappings_without_a_conversation_are_swept(db, zone: str) -> None:
    db.execute(text(f"SET LOCAL TIME ZONE '{zone}'"))
    user = User(
        email=f"u-{uuid.uuid4().hex[:8]}@example.com",
        role="client",
        password_hash=hash_password("Password123!"),
    )
    db.add(user)
    db.flush()
    owned = Conversation(user_id=user.id, type="qa")
    db.add(owned)
    db.commit()
    active = _guest(db, idle_for=timedelta(minutes=1))
    guest_chat = db.scalar(
        select(Conversation.id).where(Conversation.guest_session_id == active.id)
    )
    gone = uuid.uuid4()
    orphan = _mapping(db, gone, age=OLD)
    kept = {
        _mapping(db, gone, age=GRACE),  # exactly at the margin
        _mapping(db, gone, age=timedelta(0)),
        _mapping(db, owned.id, age=timedelta(days=30)),
        _mapping(db, guest_chat, age=timedelta(days=1)),
        # A case's mapping is never this job's, even without a conversation.
        _mapping(db, uuid.uuid4(), age=timedelta(days=30), scope_type="case"),
    }

    _run(db)

    assert _kept(db, orphan, *kept) == kept


def test_orphans_are_swept_over_several_batches(db) -> None:
    orphans = [_mapping(db, uuid.uuid4(), age=OLD) for _ in range(5)]
    result = _run(db, batch_size=2)
    assert _kept(db, *orphans) == set()
    assert result.orphan_mappings >= len(orphans)


def test_dry_run_counts_orphans_and_keeps_them(db) -> None:
    before = _run(db, dry_run=True).orphan_mappings
    orphan = _mapping(db, uuid.uuid4(), age=OLD)
    assert _run(db, dry_run=True).orphan_mappings == before + 1
    assert _kept(db, orphan) == {orphan}


# --- the command -----


def test_command_dry_run_reports_counts_only(job_sessions, caplog) -> None:
    with job_sessions() as db:
        session = _guest(db, idle_for=timedelta(hours=2))

    with caplog.at_level(logging.INFO, logger="services.guest.cleanup"):
        code = cleanup_guests.run(["--dry-run"], session_factory=job_sessions)

    assert code == 0
    with job_sessions() as db:
        assert db.get(GuestSession, session.id) is not None
    [line] = [
        r.getMessage() for r in caplog.records if "Guest cleanup" in r.getMessage()
    ]
    assert line.startswith("Guest cleanup dry run:")
    assert "sessions=" in line and "messages=" in line and "duration_ms=" in line
    assert "orphan_mappings=" in line
    assert str(session.id) not in caplog.text
    assert hash_value(session.token) not in caplog.text
    assert session.token not in caplog.text


def test_command_deletes_and_exits_zero(job_sessions, caplog) -> None:
    with job_sessions() as db:
        session = _guest(db, idle_for=timedelta(hours=2))

    with caplog.at_level(logging.INFO, logger="services.guest.cleanup"):
        code = cleanup_guests.run([], session_factory=job_sessions)

    assert code == 0
    with job_sessions() as db:
        assert db.get(GuestSession, session.id) is None
    assert "Guest cleanup done:" in caplog.text
    assert str(session.id) not in caplog.text


def test_command_exits_one_on_failure_without_details(
    job_sessions, caplog, monkeypatch
) -> None:
    secret = f"session {uuid.uuid4()} text"

    def boom(*_args, **_kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(cleanup_guests, "cleanup_guest_sessions", boom)
    with caplog.at_level(logging.ERROR, logger="services.guest.cleanup"):
        code = cleanup_guests.run([], session_factory=job_sessions)

    assert code == 1
    assert "Guest cleanup failed" in caplog.text and "RuntimeError" in caplog.text
    assert secret not in caplog.text


def test_command_rejects_a_bad_batch_size(job_sessions) -> None:
    assert cleanup_guests.run(["--batch-size", "0"], session_factory=job_sessions) == 1


def test_the_command_in_tests_cannot_delete_other_modules_rows(
    committed, job_sessions
) -> None:
    factory, make = committed
    foreign = make(timedelta(hours=2))  # as if another module had committed it

    assert cleanup_guests.run([], session_factory=job_sessions) == 0

    with job_sessions() as job:
        assert not _exists(job, foreign.id)  # the job did delete it...
    with factory() as outside:
        assert _exists(outside, foreign.id)  # ...but only until its rollback
        assert _data(outside, foreign) == (1, 2, 1)
