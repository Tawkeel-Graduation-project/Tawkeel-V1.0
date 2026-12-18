"""A degraded chat answer against PostgreSQL (SCRUM-487): the usage rows of
both attempts and the one credit it costs. Runs in a rolled-back transaction
(the ledger's own commits are savepoints on the same connection)."""

import os
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from services.llm.exceptions import ProviderUnavailableError
from services.llm.fallback import NOTICE_AR, CircuitBreaker, FallbackProvider
from services.llm.ledger import SqlLedger
from services.llm.usage import Meter, MeteredProvider, configure_meter
from services.rag.presenter import AssistantReply, ReplyKind
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.auth.dependencies import get_current_user
from app.client.router import get_chat_provider
from app.db.models import LlmUsage, User
from app.db.session import get_db
from app.main import app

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

from test_credits_integration import POLICY, _client, _rows  # noqa: E402
from test_llm_usage import MSGS, PRICE, Scripted  # noqa: E402


@pytest.fixture(scope="module")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    yield engine
    engine.dispose()


@pytest.fixture
def db(test_engine):
    connection = test_engine.connect()
    transaction = connection.begin()
    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
    )
    yield session
    session.close()
    transaction.rollback()
    connection.close()


@pytest.fixture
def api(db):
    acting: dict[str, User] = {}
    app.dependency_overrides[get_current_user] = lambda: acting["user"]

    def session():
        try:
            yield db
        except Exception:
            db.rollback()
            raise

    app.dependency_overrides[get_db] = session
    ledger = SqlLedger(
        sessionmaker(bind=db.get_bind(), join_transaction_mode="create_savepoint")
    )
    meter = Meter(ledger, prices={"gpt-x": PRICE})
    with patch("services.credits.service.Policy.from_settings", return_value=POLICY):
        try:
            with TestClient(app, raise_server_exceptions=False) as client:
                configure_meter(meter)  # startup installed the app's own
                yield client, acting
        finally:
            app.dependency_overrides.clear()


async def _ask_the_model(db, **kw):
    await kw["provider"].agenerate(MSGS)
    return uuid.uuid4(), AssistantReply(kind=ReplyKind.ANSWERED)


def test_a_degraded_answer_records_both_attempts_and_costs_one_credit(api, db) -> None:
    client, acting = api
    user = acting["user"] = _client(db)
    provider = FallbackProvider(
        MeteredProvider(
            Scripted(
                name="openai", model="gpt-x", answers=[ProviderUnavailableError("503")]
            )
        ),
        MeteredProvider(Scripted(name="local", model="qwen2.5:7b", answers=["محلي"])),
        CircuitBreaker(),
    )
    app.dependency_overrides[get_chat_provider] = lambda: provider
    with patch("app.client.router.ask", _ask_the_model):
        resp = client.post("/client/chat", json={"question": "ما حقوقي؟"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["degraded"], body["notice_ar"]) == (True, NOTICE_AR)
    assert body["credits_remaining"] == 29

    db.expire_all()
    rows = db.scalars(
        select(LlmUsage)
        .where(LlmUsage.user_id == user.id)
        .order_by(LlmUsage.created_at)
    ).all()
    assert [
        (r.provider, r.model, r.purpose, r.outcome, r.cost_usd_micros) for r in rows
    ] == [
        ("openai", "gpt-x", "chat", "error", 0),
        ("local", "qwen2.5:7b", "chat", "ok", 0),
    ]
    # One question, not given back: a degraded answer is a real answer.
    assert [r.reason for r in _rows(db, user)] == ["monthly_grant", "question"]
