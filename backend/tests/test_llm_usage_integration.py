"""Database tests for the LLM usage ledger, budgets and alerts (SCRUM-484).

``SqlLedger`` writes in its own sessions and commits for real (that is the
point: a row survives the request's rollback), so those tests use a far-off
month (2031) and delete what they wrote. Report and admin tests use the usual
rolled-back transaction.
"""

import importlib.util
import os
import threading
import uuid
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from fastapi.testclient import TestClient
from services.llm.ledger import SqlLedger
from services.llm.report import daily_usage
from services.llm.usage import (
    CHAT,
    INTAKE,
    Meter,
    MeteredProvider,
    Price,
    UsageContext,
    configure_meter,
)
from sqlalchemy import create_engine, delete, inspect, select
from sqlalchemy.orm import Session, sessionmaker

from app.auth.dependencies import get_current_user
from app.db.models import AuditEvent, LlmBudgetAlert, LlmUsage, User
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

from test_llm_usage import MSGS, Scripted, _chunks  # noqa: E402
from test_request_send_integration import _user  # noqa: E402

MIGRATION = "c41b7e9d2a56"
NOW = datetime(2031, 3, 15, 10, 0, tzinfo=UTC)  # far off: committed rows
MONTH = "2031-03"
FAR_START, FAR_END = datetime(2031, 1, 1), datetime(2032, 1, 1)


@pytest.fixture(scope="module")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    if "llm_usage" not in inspect(engine).get_table_names():
        pytest.fail("Table 'llm_usage' missing; run alembic upgrade head")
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


# --- SqlLedger: real commits, cleaned up -----


@pytest.fixture
def committed(test_engine):
    """(session factory, a committed client user); deletes 2031 rows after."""
    factory = sessionmaker(bind=test_engine, expire_on_commit=False)
    with factory() as s:
        user = User(
            role="client",
            email=f"{uuid.uuid4().hex[:10]}@example.com",
            password_hash="x",
        )
        s.add(user)
        s.commit()
    try:
        yield factory, user
    finally:
        with factory() as s:
            s.execute(
                delete(LlmUsage).where(
                    LlmUsage.created_at >= FAR_START, LlmUsage.created_at < FAR_END
                )
            )
            s.execute(delete(LlmBudgetAlert).where(LlmBudgetAlert.month.like("2031-%")))
            s.execute(delete(AuditEvent).where(AuditEvent.actor_id == user.id))
            s.execute(delete(User).where(User.id == user.id))
            s.commit()


def _meter(factory, **kwargs) -> Meter:
    return Meter(
        SqlLedger(factory),
        prices={"gpt-x": Price(1, 2)},
        clock=lambda: NOW,
        run_in_background=lambda job: job(),
        **kwargs,
    )


def _rows(factory, **where) -> list[LlmUsage]:
    with factory() as s:
        query = select(LlmUsage).where(
            LlmUsage.created_at >= FAR_START, LlmUsage.created_at < FAR_END
        )
        for key, value in where.items():
            query = query.where(getattr(LlmUsage, key) == value)
        return list(s.scalars(query))


def test_ledger_records_and_sums(committed) -> None:
    factory, user = committed
    meter = _meter(factory, monthly_budget_micros=10_000_000)
    configure_meter(meter)
    MeteredProvider(
        Scripted(answers=["a"]), UsageContext(user_id=user.id, purpose=CHAT)
    ).generate(MSGS)
    [row] = _rows(factory, user_id=user.id)
    assert (row.provider, row.model, row.purpose) == ("openai", "gpt-x", CHAT)
    assert (row.prompt_tokens, row.completion_tokens, row.total_tokens) == (
        100,
        10,
        110,
    )
    assert row.cost_usd_micros == 100 * 1 + 10 * 2
    assert row.created_at == NOW.replace(tzinfo=None)
    assert not row.estimated and row.outcome == "ok"

    month = (datetime(2031, 2, 28, 22), datetime(2031, 3, 31, 22))
    ledger = meter.ledger
    assert ledger.spent_micros(*month) == row.cost_usd_micros
    ctx = UsageContext(user_id=user.id)
    assert ledger.tokens_used(ctx, *month) == row.total_tokens
    assert ledger.tokens_used(UsageContext(user_id=uuid.uuid4()), *month) == 0
    assert ledger.tokens_used(UsageContext(), *month) == 0


def test_guest_tokens_are_counted_by_session(committed) -> None:
    factory, _ = committed
    meter = _meter(factory, monthly_budget_micros=10_000_000)
    configure_meter(meter)
    guest = UsageContext(guest_session_id="g-123", purpose=CHAT)
    MeteredProvider(Scripted(answers=["a"]), guest).generate(MSGS)
    [row] = _rows(factory, guest_session_id="g-123")
    assert row.user_id is None
    month = (datetime(2031, 2, 28, 22), datetime(2031, 3, 31, 22))
    assert meter.ledger.tokens_used(guest, *month) == row.total_tokens


def test_row_survives_the_request_rollback(committed, test_engine) -> None:
    factory, user = committed
    configure_meter(_meter(factory, monthly_budget_micros=10_000_000))
    with Session(test_engine) as request_db:
        request_db.add(
            User(
                role="client", email=f"{uuid.uuid4().hex[:10]}@x.com", password_hash="x"
            )
        )
        request_db.flush()
        MeteredProvider(
            Scripted(answers=["a"]), UsageContext(user_id=user.id, purpose=INTAKE)
        ).generate(MSGS)
        request_db.rollback()  # the request fails after the AI call
    [row] = _rows(factory, user_id=user.id)
    assert row.purpose == INTAKE


def test_cut_stream_row_is_estimated(committed) -> None:
    factory, user = committed
    configure_meter(_meter(factory, monthly_budget_micros=10_000_000))
    stream = MeteredProvider(
        Scripted(chunks=_chunks(3)),
        UsageContext(user_id=user.id, purpose=CHAT),
    ).stream(MSGS)
    next(stream)
    stream.close()
    [row] = _rows(factory, user_id=user.id)
    assert row.estimated and row.outcome == "cut"
    assert row.total_tokens > 0


def test_claim_alert_once(committed) -> None:
    factory, _ = committed
    ledger = SqlLedger(factory)
    assert ledger.claim_alert(MONTH, 80, 820, 1000)
    assert not ledger.claim_alert(MONTH, 80, 900, 1000)
    assert ledger.claim_alert(MONTH, 100, 1000, 1000)
    with factory() as s:
        alerts = s.scalars(
            select(LlmBudgetAlert)
            .where(LlmBudgetAlert.month == MONTH)
            .order_by(LlmBudgetAlert.threshold)
        ).all()
    assert [(a.threshold, a.spend_usd_micros) for a in alerts] == [
        (80, 820),
        (100, 1000),
    ]


def test_two_concurrent_claims_only_one_wins(committed) -> None:
    factory, _ = committed
    ledger = SqlLedger(factory)
    barrier = threading.Barrier(2)
    results: list[bool] = []

    def claim() -> None:
        barrier.wait()
        results.append(ledger.claim_alert(MONTH, 80, 800, 1000))

    threads = [threading.Thread(target=claim) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sorted(results) == [False, True]


def test_two_processes_crossing_80_alert_once(committed) -> None:
    """Two meters (two workers) share the DB: the alert is sent once."""
    factory, user = committed
    posted: list[str] = []
    meters = [
        Meter(
            SqlLedger(factory),
            prices={"gpt-x": Price(1, 2)},
            monthly_budget_micros=140,  # one call (120) = 86%, two = 171%
            webhook_url="https://hooks.example/x",
            clock=lambda: NOW,
            post=lambda _url, text: posted.append(text),
            run_in_background=lambda job: job(),
        )
        for _ in range(2)
    ]
    for meter in meters:  # the 2nd meter has not seen the 80% alert: it tries
        configure_meter(meter)
        MeteredProvider(
            Scripted(answers=["a"]), UsageContext(user_id=user.id, purpose=CHAT)
        ).generate(MSGS)
    with factory() as s:
        thresholds = s.scalars(
            select(LlmBudgetAlert.threshold).where(LlmBudgetAlert.month == MONTH)
        ).all()
    assert sorted(thresholds) == [80, 100]
    assert len(posted) == 2  # 80% and 100%, once each


# --- report and admin endpoints (rolled back) -----


def _usage(db: Session, at: datetime, purpose: str = CHAT, **values) -> None:
    fields = {
        "provider": "openai",
        "model": "gpt-x",
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cost_usd_micros": 20,
        **values,
    }
    db.add(LlmUsage(purpose=purpose, created_at=at, **fields))
    db.flush()


def test_daily_report_uses_cairo_days(db) -> None:
    _usage(db, datetime(2031, 2, 28, 21, 59))  # 23:59 Cairo, Feb 28
    _usage(db, datetime(2031, 2, 28, 22, 0))  # 00:00 Cairo, Mar 1
    _usage(db, datetime(2031, 3, 1, 10, 0), INTAKE, estimated=True)
    days = daily_usage(db, date(2031, 2, 28), date(2031, 3, 2))
    assert [d["date"] for d in days] == [
        date(2031, 2, 28),
        date(2031, 3, 1),
        date(2031, 3, 2),
    ]
    feb, mar1, mar2 = days
    assert feb["calls"] == 1 and set(feb["by_purpose"]) == {CHAT}
    assert mar1["calls"] == 2 and mar1["estimated_calls"] == 1
    assert mar1["total_tokens"] == 30 and mar1["cost_usd_micros"] == 40
    assert mar1["by_purpose"][INTAKE]["estimated_calls"] == 1
    assert mar2 == {
        "date": date(2031, 3, 2),
        "calls": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost_usd_micros": 0,
        "estimated_calls": 0,
        "by_purpose": {},
    }


def test_daily_report_in_summer_time(db) -> None:
    """Egypt keeps DST: in July a Cairo day starts at 21:00Z."""
    _usage(db, datetime(2031, 7, 9, 20, 59))  # Jul 9 23:59 Cairo
    _usage(db, datetime(2031, 7, 9, 21, 0))  # Jul 10 00:00 Cairo
    days = daily_usage(db, date(2031, 7, 9), date(2031, 7, 10))
    assert [d["calls"] for d in days] == [1, 1]


@pytest.fixture
def api(db, usage_meter):
    acting: dict[str, User | None] = {"user": None}

    def current_user():
        if acting["user"] is None:
            raise HTTPException(status_code=401)
        return acting["user"]

    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            usage_meter.clock = lambda: NOW
            yield client, lambda user: acting.__setitem__("user", user)
    finally:
        app.dependency_overrides.clear()


def test_admin_daily_endpoint(api, db) -> None:
    client, act_as = api
    act_as(_user(db, "admin"))
    _usage(db, datetime(2031, 3, 1, 10, 0), cost_usd_micros=1_234_567)
    resp = client.get(
        "/admin/usage/daily", params={"from": "2031-03-01", "to": "2031-03-02"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["timezone"] == "Africa/Cairo"
    assert (body["from"], body["to"]) == ("2031-03-01", "2031-03-02")
    first, second = body["days"]
    totals = {
        "calls": 1,
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cost_usd": "1.234567",
        "estimated_calls": 0,
    }
    assert first == {"date": "2031-03-01", **totals, "by_purpose": {"chat": totals}}
    assert second["calls"] == 0 and second["cost_usd"] == "0.000000"


def test_admin_status_endpoint(api, db, usage_meter) -> None:
    client, act_as = api
    act_as(_user(db, "admin"))
    usage_meter.monthly_budget_micros = 10_000_000
    usage_meter.user_daily_token_limit = 50_000
    _usage(db, datetime(2031, 2, 28, 21, 59), cost_usd_micros=5_000_000)  # February
    _usage(db, datetime(2031, 2, 28, 22, 0), cost_usd_micros=8_000_000)  # March
    _usage(db, datetime(2031, 3, 15, 9, 0), cost_usd_micros=500_000)
    db.add(
        LlmBudgetAlert(
            month=MONTH,
            threshold=80,
            spend_usd_micros=8_000_000,
            budget_usd_micros=10_000_000,
            fired_at=datetime(2031, 2, 28, 22, 0, 1),
        )
    )
    db.add(
        LlmBudgetAlert(
            month="2031-02",
            threshold=100,
            spend_usd_micros=1,
            budget_usd_micros=1,
        )
    )
    db.flush()
    resp = client.get("/admin/usage/status")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "month": MONTH,
        "timezone": "Africa/Cairo",
        "spend_usd": "8.500000",
        "budget_usd": "10.000000",
        "percent": 85.0,
        "alerts_fired": [
            {
                "threshold": 80,
                "spend_usd": "8.000000",
                "budget_usd": "10.000000",
                "fired_at": "2031-02-28T22:00:01Z",
            }
        ],
        "user_daily_token_limit": 50_000,
    }


def test_status_without_a_budget_has_no_percent(api, db, usage_meter) -> None:
    client, act_as = api
    act_as(_user(db, "admin"))
    usage_meter.monthly_budget_micros = 0
    body = client.get("/admin/usage/status").json()
    assert body["budget_usd"] == "0.000000" and body["percent"] is None


@pytest.mark.parametrize("role", ["client", "lawyer"])
@pytest.mark.parametrize(
    "path", ["/admin/usage/status", "/admin/usage/daily?from=2031-03-01&to=2031-03-01"]
)
def test_usage_endpoints_are_admin_only(api, db, role, path) -> None:
    client, act_as = api
    act_as(_user(db, role))
    assert client.get(path).status_code == 403
    act_as(None)
    assert client.get(path).status_code == 401


# --- migration -----


def _run_migration(db: Session, step: str) -> None:
    path = next(
        (Path(__file__).parents[1] / "alembic" / "versions").glob(f"{MIGRATION}_*.py")
    )
    spec = importlib.util.spec_from_file_location("usage_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db.flush()
    with Operations.context(MigrationContext.configure(db.connection())):
        getattr(module, step)()


def test_migration_down_and_up(db) -> None:
    def tables() -> set[str]:
        return set(inspect(db.connection()).get_table_names())

    _run_migration(db, "downgrade")
    assert not {"llm_usage", "llm_budget_alerts"} & tables()
    _run_migration(db, "upgrade")
    assert {"llm_usage", "llm_budget_alerts"} <= tables()
    indexes = {i["name"] for i in inspect(db.connection()).get_indexes("llm_usage")}
    assert {
        "ix_llm_usage_created_at",
        "ix_llm_usage_user_id_created_at",
        "ix_llm_usage_guest_session_id_created_at",
    } <= indexes


def test_client_audit_never_shows_budget_alerts(committed, api, usage_meter) -> None:
    """Team spend is not a client's business: crossing 80% and 100% with the
    client's own calls leaves nothing budget-related in their GET /audit."""
    factory, user = committed
    configure_meter(
        Meter(
            SqlLedger(factory),
            prices={"gpt-x": Price(1, 2)},
            monthly_budget_micros=140,  # 1st call 86%, 2nd 171%
            clock=lambda: NOW,
            run_in_background=lambda job: job(),
        )
    )
    provider = MeteredProvider(
        Scripted(answers=["a", "b"]), UsageContext(user_id=user.id, purpose=CHAT)
    )
    provider.generate(MSGS)
    provider.generate(MSGS)
    with factory() as s:
        thresholds = s.scalars(
            select(LlmBudgetAlert.threshold).where(LlmBudgetAlert.month == MONTH)
        ).all()
        assert sorted(thresholds) == [80, 100]
        assert not s.scalars(
            select(AuditEvent).where(AuditEvent.actor_id == user.id)
        ).all()
    client, act_as = api
    act_as(user)
    for path in ("/audit", "/audit?limit=100"):
        resp = client.get(path)
        assert resp.status_code == 200, resp.text
        text = resp.text.lower()
        assert all(word not in text for word in ("budget", "llm", "spend", "usd"))
