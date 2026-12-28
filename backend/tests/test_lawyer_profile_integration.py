"""Database tests for the lawyer profile (SCRUM-350).

Registration, the backfill migration (up and down), the real endpoints and
GET /client/lawyers, against PostgreSQL in a rolled-back transaction.
"""

import importlib.util
import json
import os
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from services.audit.actions import AuditAction
from services.legal.registry import CURRENT
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.db.models import AuditEvent, Case, LawyerProfile, Request, User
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

from test_request_send_integration import _intake, _user  # noqa: E402

MIGRATION = next(
    (Path(__file__).parents[1] / "alembic" / "versions").glob(
        "*_lawyer_profile_backfill.py"
    )
)


@pytest.fixture(scope="module")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    if "lawyer_profiles" not in inspect(engine).get_table_names():
        pytest.fail("Table 'lawyer_profiles' missing; run alembic upgrade head")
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
    """Yields (client, act_as); ``act_as(None)`` calls the API anonymously."""
    acting: dict[str, User | None] = {"user": None}

    def current_user():
        if acting["user"] is None:
            from fastapi import HTTPException

            raise HTTPException(status_code=401)
        return acting["user"]

    app.dependency_overrides[get_current_user] = current_user

    def session():
        try:
            yield db
        except Exception:
            db.rollback()
            raise

    app.dependency_overrides[get_db] = session
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, lambda user: acting.__setitem__("user", user)
    finally:
        app.dependency_overrides.clear()


def _profile(db: Session, user: User) -> LawyerProfile | None:
    return db.scalar(select(LawyerProfile).where(LawyerProfile.user_id == user.id))


def _register(client, role: str) -> User:
    email = f"{uuid.uuid4().hex[:10]}@example.com"
    resp = client.post(
        "/auth/register",
        json={
            "email": email,
            "password": "ValidPassword123!",
            "full_name": "أ. جديد",
            "role": role,
            "accept_terms": True,
            "accept_privacy": True,
            "terms_version": CURRENT["terms"],
            "privacy_version": CURRENT["privacy"],
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _registered_lawyer(api, db) -> tuple[User, LawyerProfile]:
    client, _ = api
    user = db.get(User, uuid.UUID(_register(client, "lawyer")))
    return user, _profile(db, user)


# --- registration -----------------------------------------------------------


def test_registering_a_lawyer_creates_an_empty_unverified_profile(api, db) -> None:
    user, profile = _registered_lawyer(api, db)
    assert profile is not None and profile.verified is False
    assert (profile.niches, profile.city, profile.fee_min, profile.bio) == (
        None,
        None,
        None,
        None,
    )


def test_registering_a_client_creates_no_profile(api, db) -> None:
    client, _ = api
    user = db.get(User, uuid.UUID(_register(client, "client")))
    assert _profile(db, user) is None


# --- backfill migration -----------------------------------------------------


def _migration():
    spec = importlib.util.spec_from_file_location("backfill", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(db: Session, step: str) -> None:
    db.flush()
    context = MigrationContext.configure(db.connection())
    with Operations.context(context):
        getattr(_migration(), step)()
    db.expire_all()


def test_backfill_up_and_down(db) -> None:
    bare = _user(db, role="lawyer")  # a lawyer from before SCRUM-350
    client = _user(db, role="client")
    with_data = _user(db, role="lawyer")
    db.add(LawyerProfile(user_id=with_data.id, bio="سيرة", verified=False))
    verified_empty = _user(db, role="lawyer")
    db.add(LawyerProfile(user_id=verified_empty.id, verified=True))
    db.commit()

    _run(db, "upgrade")
    backfilled = _profile(db, bare)
    assert backfilled is not None and backfilled.verified is False
    assert _profile(db, client) is None
    _run(db, "upgrade")  # running it again adds nothing
    count = select(LawyerProfile).where(LawyerProfile.user_id == bare.id)
    assert len(db.scalars(count).all()) == 1

    # An empty profile that a request points at is in use: keep it.
    used_user = _user(db, role="lawyer")
    used = LawyerProfile(user_id=used_user.id, verified=False)
    db.add(used)
    db.flush()
    db.add(Request(client_id=client.id, lawyer_id=used.id, status="declined"))
    db.commit()

    _run(db, "downgrade")
    assert _profile(db, bare) is None  # empty and unused: removed
    assert _profile(db, with_data) is not None
    assert _profile(db, verified_empty) is not None
    assert _profile(db, used_user) is not None


# --- endpoints --------------------------------------------------------------


def test_get_and_patch_profile(api, db) -> None:
    client, act_as = api
    user, profile = _registered_lawyer(api, db)
    act_as(user)

    assert client.get("/lawyer/profile").json() == {
        "id": str(profile.id),
        "full_name": "أ. جديد",
        "niches": [],
        "city": None,
        "fee_min": None,
        "fee_max": None,
        "years_experience": None,
        "bio": None,
        "verified": False,
        "bar_card_number": None,
    }
    full = {
        "full_name": "أ. منى سالم",
        "niches": ["labor", "civil"],
        "city": "طنطا",
        "fee_min": 800,
        "fee_max": 2500,
        "years_experience": 12,
        "bio": "محامية عمالية",
    }
    resp = client.patch("/lawyer/profile", json=full)
    assert resp.status_code == 200
    assert resp.json() == {
        "id": str(profile.id),
        **full,
        "verified": False,
        "bar_card_number": None,
    }

    # Partial: only fee_max changes; the rest is kept.
    resp = client.patch("/lawyer/profile", json={"fee_max": 3000})
    assert resp.json() == {
        "id": str(profile.id),
        **full,
        "fee_max": 3000,
        "verified": False,
        "bar_card_number": None,
    }
    db.expire_all()
    assert db.get(User, user.id).full_name == "أ. منى سالم"
    assert client.get("/lawyer/profile").json()["fee_max"] == 3000

    # fee_min above the stored fee_max
    assert client.patch("/lawyer/profile", json={"fee_min": 5000}).status_code == 422
    assert client.patch("/lawyer/profile", json={"verified": True}).status_code == 422
    db.expire_all()
    assert db.get(LawyerProfile, profile.id).verified is False


def test_audit_has_no_values(api, db) -> None:
    client, act_as = api
    user, _ = _registered_lawyer(api, db)
    act_as(user)
    secret_bio = "سيرة فيها تفاصيل خاصة"
    client.patch("/lawyer/profile", json={"bio": secret_bio, "niches": ["criminal"]})
    client.patch("/lawyer/profile", json={"bio": secret_bio})  # no change

    events = db.scalars(
        select(AuditEvent).where(
            AuditEvent.actor_id == user.id,
            AuditEvent.action == AuditAction.PROFILE_UPDATED.value,
        )
    ).all()
    assert len(events) == 1
    assert events[0].after == {"changed_fields": ["bio", "niches"]}
    assert events[0].before is None
    text = json.dumps([e.before for e in events] + [e.after for e in events])
    assert "criminal" not in text and secret_bio not in text


def test_who_can_use_the_profile_endpoints(api, db) -> None:
    client, act_as = api
    act_as(None)
    assert client.get("/lawyer/profile").status_code == 401
    act_as(_user(db, role="client"))
    assert client.get("/lawyer/profile").status_code == 403
    assert client.patch("/lawyer/profile", json={"bio": "x"}).status_code == 403


def test_only_verified_profiles_reach_clients(api, db) -> None:
    client, act_as = api
    user, profile = _registered_lawyer(api, db)
    act_as(user)
    client.patch(
        "/lawyer/profile",
        json={"niches": ["labor"], "city": "المنصورة", "fee_min": 300, "fee_max": 900},
    )
    owner = _user(db)
    _intake(db, owner)  # a client who could send a request
    act_as(owner)

    ids = {item["id"] for item in client.get("/client/lawyers").json()}
    assert str(profile.id) not in ids  # unverified: invisible

    # manual verification; the CHECK keeps status and flag in step
    profile.verified, profile.verification_status = True, "approved"
    db.commit()
    act_as(user)
    client.patch("/lawyer/profile", json={"city": "طنطا", "years_experience": 4})
    act_as(owner)
    listed = {i["id"]: i for i in client.get("/client/lawyers").json()}
    assert listed[str(profile.id)] == {
        "id": str(profile.id),
        "full_name": "أ. جديد",
        "niches": ["labor"],
        "city": "طنطا",
        "fee_min": 300,
        "fee_max": 900,
        "years_experience": 4,
        "bio": None,
        "verified": True,  # SCRUM-551: the card's verified badge
        "availability": [],  # SCRUM-378: weekly slots, none set here
    }
    resp = client.post(
        f"/client/intakes/{_intake(db, owner).id}/send",
        json={"lawyer_id": str(profile.id)},
    )
    assert resp.status_code == 201


# --- admin: list and verify (SCRUM-350 amendment) ---------------------------

COMPLETE = {"niches": ["labor"], "city": "طنطا", "fee_min": 300, "fee_max": 900}


def _complete_lawyer(api, db) -> tuple[User, LawyerProfile]:
    client, act_as = api
    user, profile = _registered_lawyer(api, db)
    act_as(user)
    assert client.patch("/lawyer/profile", json=COMPLETE).status_code == 200
    return user, profile


def _admin_list(client, **params) -> list[dict]:
    query = {"limit": 100, **params}
    resp = client.get("/admin/lawyers", params=query)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_admin_lists_and_filters_lawyers(api, db) -> None:
    client, act_as = api
    pending, pending_profile = _registered_lawyer(api, db)
    _, done_profile = _complete_lawyer(api, db)
    done_profile.verified, done_profile.verification_status = True, "approved"
    db.commit()
    act_as(_user(db, role="admin"))

    unverified = {i["id"]: i for i in _admin_list(client, verified="false")}
    verified = {i["id"]: i for i in _admin_list(client, verified="true")}
    everyone = [i["id"] for i in _admin_list(client)]
    assert str(pending_profile.id) in unverified
    assert str(pending_profile.id) not in verified
    assert str(done_profile.id) in verified and str(done_profile.id) in everyone
    item = unverified[str(pending_profile.id)]
    assert item["email"] == pending.email and item["created_at"].endswith("Z")
    assert set(item) == {
        "id",
        "full_name",
        "niches",
        "city",
        "fee_min",
        "fee_max",
        "years_experience",
        "bio",
        "verified",
        "bar_card_number",
        "email",
        "created_at",
        "verification_status",
        "submitted_at",
        "decided_at",
        "rejection_reason_code",
    }
    # Newest registration first, and paging walks the same order.
    times = [i["created_at"] for i in _admin_list(client)]
    assert times == sorted(times, reverse=True)
    assert _admin_list(client, limit=1, offset=1) == _admin_list(client)[1:2]


def test_verify_publishes_and_unverify_hides(api, db) -> None:
    client, act_as = api
    _, profile = _complete_lawyer(api, db)
    admin = _user(db, role="admin")
    owner = _user(db)

    act_as(owner)
    assert str(profile.id) not in {
        i["id"] for i in client.get("/client/lawyers").json()
    }

    act_as(admin)
    resp = client.post(f"/admin/lawyers/{profile.id}/verify")
    assert resp.status_code == 200 and resp.json()["verified"] is True
    assert client.post(f"/admin/lawyers/{profile.id}/verify").status_code == 200

    act_as(owner)
    listed = {i["id"]: i for i in client.get("/client/lawyers").json()}
    assert listed[str(profile.id)]["city"] == "طنطا"

    act_as(admin)
    assert (
        client.post(f"/admin/lawyers/{profile.id}/unverify").json()["verified"] is False
    )
    act_as(owner)
    assert str(profile.id) not in {
        i["id"] for i in client.get("/client/lawyers").json()
    }

    # One test transaction means one now(): compare without order.
    events = db.scalars(select(AuditEvent).where(AuditEvent.actor_id == admin.id)).all()
    assert sorted(e.action for e in events) == ["lawyer.unverified", "lawyer.verified"]
    assert all(e.after == {"lawyer_profile_id": str(profile.id)} for e in events)


def test_incomplete_profile_is_409(api, db) -> None:
    client, act_as = api
    _, profile = _registered_lawyer(api, db)  # no niches, no city
    admin = _user(db, role="admin")
    act_as(admin)
    resp = client.post(f"/admin/lawyers/{profile.id}/verify")
    assert resp.status_code == 409
    assert resp.json()["detail"] == "Profile is incomplete; missing: niches, city"
    db.expire_all()
    assert db.get(LawyerProfile, profile.id).verified is False
    assert (
        db.scalars(select(AuditEvent).where(AuditEvent.actor_id == admin.id)).all()
        == []
    )


def test_admin_roles_and_unknown_id(api, db) -> None:
    client, act_as = api
    _, profile = _complete_lawyer(api, db)
    for user in (None, _user(db), db.get(User, profile.user_id)):
        act_as(user)
        expected = 401 if user is None else 403
        assert client.get("/admin/lawyers").status_code == expected
        verify = client.post(f"/admin/lawyers/{profile.id}/verify")
        assert verify.status_code == expected
    db.expire_all()
    assert db.get(LawyerProfile, profile.id).verified is False
    act_as(_user(db, role="admin"))
    for action in ("verify", "unverify"):
        assert client.post(f"/admin/lawyers/{uuid.uuid4()}/{action}").status_code == 404


def test_unverify_declines_sent_requests_keeps_cases_and_blocks_sends(api, db) -> None:
    client, act_as = api
    lawyer, profile = _complete_lawyer(api, db)
    admin = _user(db, role="admin")
    owner = _user(db)
    act_as(admin)
    client.post(f"/admin/lawyers/{profile.id}/verify")

    act_as(owner)
    sent = client.post(
        f"/client/intakes/{_intake(db, owner).id}/send",
        json={"lawyer_id": str(profile.id)},
    )
    assert sent.status_code == 201
    accepted_id = sent.json()["id"]
    waiting = client.post(
        f"/client/intakes/{_intake(db, owner).id}/send",
        json={"lawyer_id": str(profile.id)},
    ).json()["id"]
    act_as(lawyer)
    case_id = client.post(f"/lawyer/requests/{accepted_id}/accept").json()["case_id"]

    act_as(admin)
    assert client.post(f"/admin/lawyers/{profile.id}/unverify").status_code == 200

    db.expire_all()
    assert db.get(Request, uuid.UUID(accepted_id)).status == "accepted"
    # SCRUM-550: a request still waiting is declined, so the client can resend.
    assert db.get(Request, uuid.UUID(waiting)).status == "declined"
    case = db.get(Case, uuid.UUID(case_id))
    assert case is not None and case.status == "open"
    # The lawyer still works on what they have.
    act_as(lawyer)
    assert client.get(f"/lawyer/cases/{case_id}").status_code == 200
    assert client.get(f"/lawyer/requests/{waiting}").status_code == 200
    # But no new request can reach them.
    act_as(owner)
    blocked = client.post(
        f"/client/intakes/{_intake(db, owner).id}/send",
        json={"lawyer_id": str(profile.id)},
    )
    assert blocked.status_code == 404
