"""Database tests for the placeholder mapping (SCRUM-532).

``redaction_placeholders`` in PostgreSQL, inside a rolled-back transaction:
the store's own commits only release savepoints, so nothing is kept.
"""

import importlib.util
import os
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from redaction_fakes import FakeDetector
from services.llm.models import LLMMessage
from services.llm.redaction import (
    EntityType,
    RedactionScope,
    SqlPlaceholderStore,
    build_placeholder_filter,
    redaction_scope,
)
from services.llm.redaction.normalize import lookup_key
from services.llm.redaction.store import _open
from sqlalchemy import create_engine, delete, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import RedactionPlaceholder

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

MIGRATION = "e2a9f6c3d814"
NAME = "أحمد محمود"
OTHER = "منى علي"
PHONE = "01012345678"
VALUES = {NAME: EntityType.PERSON, OTHER: EntityType.PERSON, PHONE: EntityType.PHONE}


@pytest.fixture(scope="module")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    if "redaction_placeholders" not in inspect(engine).get_table_names():
        pytest.fail("Table 'redaction_placeholders' missing; run alembic upgrade head")
    yield engine
    engine.dispose()


@pytest.fixture
def connection(test_engine):
    connection = test_engine.connect()
    transaction = connection.begin()
    yield connection
    transaction.rollback()
    connection.close()


@pytest.fixture
def sessions(connection):
    """A session factory like the app's, bound to the test transaction."""

    def factory() -> Session:
        return Session(
            bind=connection,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        )

    return factory


def rows(sessions, scope_id: uuid.UUID) -> list[RedactionPlaceholder]:
    with sessions() as s:
        return list(
            s.scalars(
                select(RedactionPlaceholder)
                .where(RedactionPlaceholder.scope_id == scope_id)
                .order_by(RedactionPlaceholder.placeholder)
            )
        )


def test_mapping_is_stored_and_reused_across_turns_and_filters(sessions) -> None:
    conversation = uuid.uuid4()
    first = build_placeholder_filter(FakeDetector(VALUES), sessions)
    with redaction_scope("conversation", conversation):
        turn1 = first.prepare([LLMMessage.user(f"أنا {NAME}")])
        turn2 = first.prepare([LLMMessage.user(f"و{OTHER} و{NAME}، هاتفي {PHONE}")])
    assert turn1.messages[0].content == "أنا [شخص_1]"
    assert turn2.messages[0].content == "و[شخص_2] و[شخص_1]، هاتفي [هاتف_1]"

    # A new filter (e.g. after a restart) for the same conversation, whose
    # detector finds nothing: the stored mapping still applies.
    later = build_placeholder_filter(FakeDetector({}), sessions)
    with redaction_scope("conversation", conversation):
        turn3 = later.prepare([LLMMessage.assistant(f"مرحباً {OTHER}، رقمك {PHONE}")])
    assert turn3.messages[0].content == "مرحباً [شخص_2]، رقمك [هاتف_1]"
    assert turn3.restore("[شخص_1] و[شخص_2] و[هاتف_1]") == f"{NAME} و{OTHER} و{PHONE}"

    stored = rows(sessions, conversation)
    assert [(r.scope_type, r.entity_type, r.placeholder) for r in stored] == [
        ("conversation", "person", "[شخص_1]"),
        ("conversation", "person", "[شخص_2]"),
        ("conversation", "phone", "[هاتف_1]"),
    ]
    by_placeholder = {r.placeholder: r for r in stored}
    assert by_placeholder["[شخص_1]"].original_value != NAME
    assert NAME not in by_placeholder["[شخص_1]"].original_value
    assert _open(by_placeholder["[شخص_1]"].original_value) == NAME
    assert by_placeholder["[شخص_1]"].lookup_key == lookup_key(EntityType.PERSON, NAME)
    assert all(r.lookup_key != r.original_value for r in stored)


def test_scopes_are_isolated_in_the_database(sessions) -> None:
    f = build_placeholder_filter(FakeDetector(VALUES), sessions)
    a, b = uuid.uuid4(), uuid.uuid4()
    with redaction_scope("conversation", a):
        f.prepare([LLMMessage.user(f"{NAME} {OTHER}")])
    with redaction_scope("case", a):
        in_case = f.prepare([LLMMessage.user(OTHER)])
    with redaction_scope("conversation", b):
        in_b = f.prepare([LLMMessage.user(OTHER)])
    assert in_case.messages[0].content == "[شخص_1]"
    assert in_b.messages[0].content == "[شخص_1]"
    assert in_b.restore("[شخص_2]") == "الشخص"
    assert {(r.scope_type, r.placeholder) for r in rows(sessions, a)} == {
        ("conversation", "[شخص_1]"),
        ("conversation", "[شخص_2]"),
        ("case", "[شخص_1]"),
    }


def test_get_or_create_is_idempotent(sessions) -> None:
    store = SqlPlaceholderStore(sessions)
    scope = RedactionScope("conversation", uuid.uuid4())
    key = lookup_key(EntityType.PERSON, NAME)
    one = store.get_or_create(scope, EntityType.PERSON, NAME, key)
    two = store.get_or_create(scope, EntityType.PERSON, "  احمد  محمود ", key)
    reused = store.get_or_create(scope, EntityType.PERSON, "  أحمد  محمود ", "old-key")
    assert one == two == reused
    assert one.placeholder == "[شخص_1]" and two.value == NAME
    assert len(store.load(scope)) == 1


@pytest.mark.parametrize(
    "duplicate",
    [
        {"placeholder": "[شخص_1]", "lookup_key": "b" * 64},  # same placeholder
        {"placeholder": "[شخص_2]", "lookup_key": "a" * 64},  # same value
    ],
)
def test_unique_keys(sessions, duplicate) -> None:
    scope_id = uuid.uuid4()
    base = dict(
        scope_type="conversation",
        scope_id=scope_id,
        entity_type="person",
        original_value="x",
    )
    with sessions() as s:
        s.add(RedactionPlaceholder(**base, placeholder="[شخص_1]", lookup_key="a" * 64))
        s.commit()
        s.add(RedactionPlaceholder(**base, **duplicate))
        with pytest.raises(IntegrityError):
            s.flush()
        s.rollback()


def test_scope_type_is_checked(sessions) -> None:
    with sessions() as s:
        s.add(
            RedactionPlaceholder(
                scope_type="user",
                scope_id=uuid.uuid4(),
                entity_type="person",
                placeholder="[شخص_1]",
                original_value="x",
                lookup_key="a" * 64,
            )
        )
        with pytest.raises(IntegrityError):
            s.flush()
        s.rollback()


def test_rows_of_a_conversation_can_be_deleted_by_scope(sessions) -> None:
    """How SCRUM-560 finds them: (scope_type, scope_id)."""
    f = build_placeholder_filter(FakeDetector(VALUES), sessions)
    gone, kept = uuid.uuid4(), uuid.uuid4()
    for scope_id in (gone, kept):
        with redaction_scope("conversation", scope_id):
            f.prepare([LLMMessage.user(NAME)])
    with sessions() as s:
        s.execute(
            delete(RedactionPlaceholder).where(
                RedactionPlaceholder.scope_type == "conversation",
                RedactionPlaceholder.scope_id == gone,
            )
        )
        s.commit()
    assert rows(sessions, gone) == [] and len(rows(sessions, kept)) == 1


def _run_migration(connection, direction: str) -> None:
    (path,) = (Path(__file__).parents[1] / "alembic" / "versions").glob(
        f"{MIGRATION}_*.py"
    )
    spec = importlib.util.spec_from_file_location("redaction_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(connection)):
        getattr(module, direction)()


def test_migration_downgrade_then_upgrade(connection) -> None:
    """In the rolled-back transaction: downgrade drops the table, upgrade
    recreates it with its keys."""
    _run_migration(connection, "downgrade")
    assert "redaction_placeholders" not in inspect(connection).get_table_names()

    _run_migration(connection, "upgrade")
    inspector = inspect(connection)
    assert "redaction_placeholders" in inspector.get_table_names()
    columns = {c["name"]: c for c in inspector.get_columns("redaction_placeholders")}
    assert set(columns) == {
        "id",
        "scope_type",
        "scope_id",
        "entity_type",
        "placeholder",
        "original_value",
        "lookup_key",
        "created_at",
    }
    assert not any(c["nullable"] for c in columns.values())
    uniques = {
        u["name"]: u["column_names"]
        for u in inspector.get_unique_constraints("redaction_placeholders")
    }
    assert uniques == {
        "uq_redaction_placeholders_placeholder": [
            "scope_type",
            "scope_id",
            "placeholder",
        ],
        "uq_redaction_placeholders_value": [
            "scope_type",
            "scope_id",
            "entity_type",
            "lookup_key",
        ],
    }
    checks = inspector.get_check_constraints("redaction_placeholders")
    assert [c["name"] for c in checks] == ["ck_redaction_placeholders_scope_type"]


def test_outbound_filter_persists_llm_pii_redacted_audit_event(
    sessions, test_engine
) -> None:
    from services.audit.actions import AuditAction
    from services.audit.timeline import SYSTEM_ACTOR_ID
    from services.llm.redaction.outbound_filter import build_default_outbound_filter

    from app.db.models import AuditEvent, Conversation, User

    flt = build_default_outbound_filter(session_factory=sessions)

    # 1. Unscoped call uses seeded SYSTEM_ACTOR_ID without FK errors.
    flt.prepare([LLMMessage.user("الرقم القومي 29901011234567")])

    with sessions() as s:
        events = list(
            s.scalars(
                select(AuditEvent)
                .where(
                    AuditEvent.action == AuditAction.LLM_PII_REDACTED.value,
                    AuditEvent.actor_id == SYSTEM_ACTOR_ID,
                )
                .order_by(AuditEvent.created_at.desc())
            ).all()
        )
        assert events
        assert events[0].after == {"detected_kinds": ["national_id"]}
        assert "29901011234567" not in str(events[0].after)

        # 2. Scoped conversation resolves actor_id to the owning user.
        uid = uuid.uuid4()
        conv_id = uuid.uuid4()
        s.add(
            User(
                id=uid,
                email=f"audit-{uid.hex[:8]}@example.com",
                role="client",
                password_hash="h",
            )
        )
        s.flush()
        s.add(Conversation(id=conv_id, user_id=uid, type="qa"))
        s.commit()

    with redaction_scope("conversation", conv_id):
        flt.prepare([LLMMessage.user("هاتف 01012345678")])

    with sessions() as s:
        user_events = list(
            s.scalars(
                select(AuditEvent).where(
                    AuditEvent.action == AuditAction.LLM_PII_REDACTED.value,
                    AuditEvent.actor_id == uid,
                )
            ).all()
        )
        assert len(user_events) == 1
        assert user_events[0].after == {"detected_kinds": ["phone"]}
        s.execute(
            delete(AuditEvent).where(AuditEvent.actor_id.in_([uid, SYSTEM_ACTOR_ID]))
        )
        s.execute(
            delete(RedactionPlaceholder).where(RedactionPlaceholder.scope_id == conv_id)
        )
        s.execute(delete(Conversation).where(Conversation.id == conv_id))
        s.execute(delete(User).where(User.id == uid))
        s.commit()
