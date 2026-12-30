"""Database tests for versioned legal texts and consents (SCRUM-558).

Real endpoints against PostgreSQL in a rolled-back transaction, with
authentication overridden to pick the acting user. Nothing is committed for real.
"""

import importlib.util
import os
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from fastapi.testclient import TestClient
from services.legal import registry
from services.legal.consent import missing_account_consents, record_consent
from services.legal.registry import CURRENT, LegalText, get_text
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.db.models import Consent, LawyerProfile, Request, User, Workflow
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

from test_request_send_integration import VALUES, _intake, _lawyer, _user  # noqa: E402

MIGRATION = "f3c81a5e2b67"
CONSENT = {
    "accept_terms": True,
    "accept_privacy": True,
    "terms_version": CURRENT["terms"],
    "privacy_version": CURRENT["privacy"],
}


@pytest.fixture(scope="module")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    if "document_sha256" not in {
        c["name"] for c in inspect(engine).get_columns("consents")
    }:
        pytest.fail("consents.document_sha256 missing; run alembic upgrade head")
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
def api(db, monkeypatch):
    """Yields (client, act_as) with the real consent check (not the conftest
    default); ``act_as(None)`` calls the API anonymously."""
    monkeypatch.setattr(
        "app.legal.dependencies.missing_account_consents", missing_account_consents
    )
    acting: dict[str, User | None] = {"user": None}

    def current_user():
        if acting["user"] is None:
            raise HTTPException(status_code=401)
        return acting["user"]

    def session():
        try:
            yield db
        except Exception:
            db.rollback()
            raise

    app.dependency_overrides[get_current_user] = current_user
    app.dependency_overrides[get_db] = session
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, lambda user: acting.__setitem__("user", user)
    finally:
        app.dependency_overrides.clear()


def _consents(db: Session, user_id, doc: str | None = None) -> list[Consent]:
    db.expire_all()
    query = select(Consent).where(Consent.user_id == user_id)
    if doc:
        query = query.where(Consent.type == doc)
    return list(db.scalars(query.order_by(Consent.consented_at, Consent.id)))


def _accept_all(db: Session, user: User) -> None:
    for doc in ("terms", "privacy"):
        record_consent(db, user.id, doc)
    db.commit()


def _bump_terms(monkeypatch) -> str:
    v2 = LegalText("terms", "terms-2027-01-v2", "نص الشروط الجديد", "a" * 64)
    texts = {**registry._all(), ("terms", v2.version): v2}
    monkeypatch.setattr(registry, "_all", lambda: texts)
    monkeypatch.setitem(CURRENT, "terms", v2.version)
    return v2.version


# --- registration ------------------------------------------------------------


@pytest.mark.parametrize("role", ["client", "lawyer"])
def test_register_writes_the_user_and_both_consents(api, db, role) -> None:
    client, _ = api
    email = f"{uuid.uuid4().hex[:10]}@example.com"
    resp = client.post(
        "/auth/register",
        json={
            "email": email,
            "password": "ValidPassword123!",
            "full_name": "مستخدم",
            "role": role,
            **CONSENT,
        },
    )
    assert resp.status_code == 201, resp.text

    user = db.scalar(select(User).where(User.email == email))
    rows = _consents(db, user.id)
    assert sorted((c.type, c.document_version) for c in rows) == [
        ("privacy", CURRENT["privacy"]),
        ("terms", CURRENT["terms"]),
    ]
    for c in rows:
        assert c.document_sha256 == get_text(c.type).sha256
        assert c.consented_at is not None and c.request_id is None
    profile = db.scalar(select(LawyerProfile).where(LawyerProfile.user_id == user.id))
    assert (profile is not None) == (role == "lawyer")


def test_register_writes_nothing_if_a_consent_fails(api, db, monkeypatch) -> None:
    """User, lawyer profile and consents share one transaction."""
    client, _ = api

    def failing(db_, user_id, doc, version=None, **kw):
        if doc == "privacy":
            raise IntegrityError("insert", {}, Exception("boom"))
        return record_consent(db_, user_id, doc, version, **kw)

    monkeypatch.setattr("app.auth.service.record_consent", failing)
    email = f"{uuid.uuid4().hex[:10]}@example.com"
    resp = client.post(
        "/auth/register",
        json={
            "email": email,
            "password": "ValidPassword123!",
            "full_name": "مستخدم",
            "role": "lawyer",
            **CONSENT,
        },
    )

    assert resp.status_code == 409
    db.expire_all()
    assert db.scalar(select(User).where(User.email == email)) is None
    assert (
        db.scalar(
            select(func.count())
            .select_from(LawyerProfile)
            .join(User)
            .where(User.email == email)
        )
        == 0
    )


def test_register_with_a_stale_version_writes_nothing(api, db) -> None:
    client, _ = api
    email = f"{uuid.uuid4().hex[:10]}@example.com"
    resp = client.post(
        "/auth/register",
        json={
            "email": email,
            "password": "ValidPassword123!",
            "full_name": "مستخدم",
            "role": "client",
            **CONSENT,
            "privacy_version": "privacy-2020-01-v1",
        },
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["versions"] == {
        "terms": CURRENT["terms"],
        "privacy": CURRENT["privacy"],
    }
    assert db.scalar(select(User).where(User.email == email)) is None


# --- enforcement with real rows -------------------------------------------------


def test_existing_user_without_consents_is_blocked_until_accepting(api, db) -> None:
    client, act_as = api
    user = _user(db)  # like a user created before SCRUM-558: no consents
    act_as(user)

    blocked = client.get("/client/requests")
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["missing"] == ["terms", "privacy"]
    assert client.get("/auth/me").json()["consent_required"] == ["terms", "privacy"]

    first = client.post(
        "/me/consents", json={"type": "terms", "version": CURRENT["terms"]}
    )
    assert first.status_code == 201
    assert client.get("/client/requests").json()["detail"]["missing"] == ["privacy"]

    assert (
        client.post(
            "/me/consents", json={"type": "privacy", "version": CURRENT["privacy"]}
        ).status_code
        == 201
    )
    assert client.get("/client/requests").status_code == 200
    assert client.get("/auth/me").json()["consent_required"] == []

    again = client.post(
        "/me/consents", json={"type": "terms", "version": CURRENT["terms"]}
    )
    assert again.status_code == 200 and again.json()["id"] == first.json()["id"]

    listed = client.get("/me/consents").json()
    assert len(listed) == 2 and len(_consents(db, user.id)) == 2
    assert {c["type"] for c in listed} == {"terms", "privacy"}
    assert all(c["sha256"] == get_text(c["type"]).sha256 for c in listed)


def test_a_new_terms_version_forces_re_consent(api, db, monkeypatch) -> None:
    client, act_as = api
    user = _user(db)
    _accept_all(db, user)
    act_as(user)
    assert client.get("/client/requests").status_code == 200

    accepted = CURRENT["terms"]
    v2 = _bump_terms(monkeypatch)

    blocked = client.get("/client/requests")
    assert blocked.status_code == 403
    assert blocked.json()["detail"] == {
        "code": "consent_required",
        "missing": ["terms"],
        "versions": {"terms": v2},
    }
    old = client.post("/me/consents", json={"type": "terms", "version": accepted})
    assert old.status_code == 409
    assert old.json()["detail"] == {"code": "stale_version", "versions": {"terms": v2}}

    assert (
        client.post("/me/consents", json={"type": "terms", "version": v2}).status_code
        == 201
    )
    assert client.get("/client/requests").status_code == 200
    # The old acceptance is kept: the history is append-only. (Both rows come
    # from one test transaction, so they share consented_at: compare unordered.)
    versions = sorted(c.document_version for c in _consents(db, user.id, "terms"))
    assert versions == sorted([accepted, v2])


def test_admin_without_consents_is_not_blocked(api, db) -> None:
    client, act_as = api
    admin = _user(db, role="admin")
    act_as(admin)
    assert client.get("/admin/lawyers").status_code == 200
    # ...but /auth/me still tells the admin what is missing.
    assert client.get("/auth/me").json()["consent_required"] == ["terms", "privacy"]


# --- append-only -----------------------------------------------------------------


def test_consents_cannot_be_updated(db) -> None:
    user = _user(db)
    consent = record_consent(db, user.id, "terms")
    db.commit()

    with pytest.raises(DBAPIError, match="append-only"), db.begin_nested():
        db.execute(
            text("UPDATE consents SET document_version = 'x' WHERE id = :id"),
            {"id": consent.id},
        )
    # DELETE stays possible (account deletion, SCRUM-560).
    db.execute(text("DELETE FROM consents WHERE id = :id"), {"id": consent.id})
    assert _consents(db, user.id) == []


# --- share_summary on approve and send --------------------------------------------


def _share_consents(db: Session, user: User) -> list[Consent]:
    return _consents(db, user.id, "share_summary")


def test_approve_without_version_records_the_current_text(db) -> None:
    owner = _user(db)
    _intake(db, owner)  # approves through the service with no version
    (consent,) = _share_consents(db, owner)
    assert consent.document_version == CURRENT["share_summary"]
    assert consent.document_sha256 == get_text("share_summary").sha256


@pytest.mark.parametrize("version", [None, CURRENT["share_summary"]])
def test_approve_endpoint_accepts_omitted_or_current_version(api, db, version) -> None:
    client, act_as = api
    owner = _user(db)
    _accept_all(db, owner)
    wf = _intake(db, owner, approve=False)
    act_as(owner)
    body = {"confirmed": True, "fields": VALUES}
    if version:
        body["share_summary_version"] = version

    resp = client.post(f"/client/intakes/{wf.id}/approve", json=body)

    assert resp.status_code == 200, resp.text
    (consent,) = _share_consents(db, owner)
    assert consent.document_version == CURRENT["share_summary"]
    assert consent.document_sha256 == get_text("share_summary").sha256


def test_approve_with_stale_version_is_409_and_changes_nothing(api, db) -> None:
    client, act_as = api
    owner = _user(db)
    _accept_all(db, owner)
    wf = _intake(db, owner, approve=False)
    act_as(owner)

    resp = client.post(
        f"/client/intakes/{wf.id}/approve",
        json={
            "confirmed": True,
            "fields": VALUES,
            "share_summary_version": "share-summary-v1",  # the old placeholder
        },
    )

    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "code": "stale_version",
        "versions": {"share_summary": CURRENT["share_summary"]},
    }
    assert _share_consents(db, owner) == []
    db.expire_all()
    assert db.get(Workflow, wf.id).state["phase"] == "SUMMARY_REVIEW"


@pytest.mark.parametrize("version", [None, CURRENT["share_summary"]])
def test_send_records_the_current_text_with_the_request(api, db, version) -> None:
    client, act_as = api
    owner = _user(db)
    _accept_all(db, owner)
    wf = _intake(db, owner)
    lawyer = _lawyer(db)
    act_as(owner)
    body = {"lawyer_id": str(lawyer.id)}
    if version:
        body["share_summary_version"] = version

    resp = client.post(f"/client/intakes/{wf.id}/send", json=body)

    assert resp.status_code == 201, resp.text
    (sent,) = [c for c in _share_consents(db, owner) if c.request_id is not None]
    assert str(sent.request_id) == resp.json()["id"]
    assert sent.document_version == CURRENT["share_summary"]
    assert sent.document_sha256 == get_text("share_summary").sha256


def test_send_with_stale_version_is_409_and_sends_nothing(api, db) -> None:
    client, act_as = api
    owner = _user(db)
    _accept_all(db, owner)
    wf = _intake(db, owner)
    lawyer = _lawyer(db)
    act_as(owner)
    before = len(_share_consents(db, owner))

    resp = client.post(
        f"/client/intakes/{wf.id}/send",
        json={"lawyer_id": str(lawyer.id), "share_summary_version": "old"},
    )

    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "stale_version"
    db.expire_all()
    assert list(db.scalars(select(Request).where(Request.intake_id == wf.id))) == []
    assert len(_share_consents(db, owner)) == before


# --- seed ---------------------------------------------------------------------------


def test_seed_gives_every_demo_user_the_current_consents(db) -> None:
    from scripts.seed import USERS, seed

    admin_email = USERS[0]["email"]
    if db.scalar(select(User).where(User.email == admin_email)) is None:
        # A demo user seeded before SCRUM-558: exists, no consents.
        db.add(User(email=admin_email, role="admin", password_hash="x"))
        db.commit()

    seed(db)
    users = [db.scalar(select(User).where(User.email == u["email"])) for u in USERS]
    assert all(missing_account_consents(db, u.id) == [] for u in users)

    count = db.scalar(select(func.count()).select_from(Consent))
    seed(db)  # idempotent
    assert db.scalar(select(func.count()).select_from(Consent)) == count


# --- migration ------------------------------------------------------------------------


def _run_migration(db: Session, step: str) -> None:
    path = next(
        (Path(__file__).parents[1] / "alembic" / "versions").glob(f"{MIGRATION}_*.py")
    )
    spec = importlib.util.spec_from_file_location("consent_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db.flush()
    with Operations.context(MigrationContext.configure(db.connection())):
        getattr(module, step)()


def _shape(db: Session) -> tuple[bool, bool, bool, bool]:
    insp = inspect(db.connection())
    trigger = "SELECT count(*) FROM pg_trigger WHERE tgname = 'consents_no_update'"
    function = "SELECT count(*) FROM pg_proc WHERE proname = 'consents_append_only'"
    return (
        "document_sha256" in {c["name"] for c in insp.get_columns("consents")},
        "ix_consents_user_id_type" in {i["name"] for i in insp.get_indexes("consents")},
        db.scalar(text(trigger)) == 1,
        db.scalar(text(function)) == 1,
    )


def test_migration_down_up(db) -> None:
    """Runs inside the rolled-back test transaction (PostgreSQL DDL is
    transactional), so the database stays at head."""
    user = _user(db)
    record_consent(db, user.id, "terms")
    assert _shape(db) == (True, True, True, True)
    for _ in range(2):
        _run_migration(db, "downgrade")
        assert _shape(db) == (False, False, False, False)
        _run_migration(db, "upgrade")
        assert _shape(db) == (True, True, True, True)
    # Rows kept across the round trip lose only the hash; updates are blocked again.
    with pytest.raises(DBAPIError, match="append-only"), db.begin_nested():
        db.execute(
            text("UPDATE consents SET type = 'x' WHERE user_id = :u"), {"u": user.id}
        )
