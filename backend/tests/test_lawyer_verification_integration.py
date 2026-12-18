"""Lawyer verification review against PostgreSQL (SCRUM-548): upload, submit,
the admin queue, audited image views, approve / reject, the self-review guard,
/verify and /unverify, the migration and deletion.

Runs in a rolled-back transaction; images go to a temporary store.
"""

import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from services.security.deletion import delete_user_personal_data
from services.security.verification_storage import (
    DOC_KINDS,
    EncryptedVerificationStore,
)
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.account.router import get_verification_store
from app.auth.dependencies import get_current_user
from app.db.models import AuditEvent, LawyerProfile, User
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

from test_request_send_integration import _user  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"j" * 32
MIGRATION = next(
    (Path(__file__).parents[1] / "alembic" / "versions").glob("e4a8c2f6b913_*.py")
)


@pytest.fixture(scope="module")
def test_engine():
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    columns = {c["name"] for c in inspect(engine).get_columns("lawyer_profiles")}
    if "verification_status" not in columns:
        pytest.fail("verification_status missing; run alembic upgrade head")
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
def store(tmp_path):
    store = EncryptedVerificationStore(
        root=tmp_path, secret="verification-storage-secret-32chars"
    )
    # set_verified builds its own store for the purge it does at approval.
    with patch(
        "services.lawyers.profile.EncryptedVerificationStore", return_value=store
    ):
        yield store


@pytest.fixture
def api(db, store):
    acting: dict[str, User] = {}
    app.dependency_overrides[get_current_user] = lambda: acting["user"]
    app.dependency_overrides[get_verification_store] = lambda: store

    def session():
        try:
            yield db
        except Exception:
            db.rollback()
            raise

    app.dependency_overrides[get_db] = session

    def act_as(user: User) -> None:
        acting["user"] = user

    try:
        with TestClient(app) as client:
            yield client, act_as
    finally:
        app.dependency_overrides.clear()


def _lawyer(db: Session, *, complete: bool = True, name: str = "أ. منى") -> User:
    user = _user(db, role="lawyer", name=name if complete else None)
    db.add(
        LawyerProfile(
            user_id=user.id,
            niches=["labor"] if complete else None,
            city="طنطا" if complete else None,
            bar_card_number="BAR-77" if complete else None,
        )
    )
    db.commit()
    return user


def _profile(db: Session, user: User) -> LawyerProfile:
    db.expire_all()
    return db.scalar(select(LawyerProfile).where(LawyerProfile.user_id == user.id))


def _upload_all(client) -> None:
    for kind in DOC_KINDS:
        resp = client.put(
            f"/lawyer/verification/documents/{kind}",
            content=JPEG,
            headers={"Content-Type": "image/jpeg"},
        )
        assert resp.status_code == 200, resp.text


def _pending(api, db, **kw) -> tuple[User, LawyerProfile]:
    client, act_as = api
    user = _lawyer(db, **kw)
    act_as(user)
    _upload_all(client)
    assert client.post("/lawyer/verification/submit").status_code == 200
    return user, _profile(db, user)


def _events(db: Session, action: str) -> list[AuditEvent]:
    """This test's events: now() is the start of the test's transaction, so
    events other runs committed to the same database are left out."""
    return list(
        db.scalars(
            select(AuditEvent).where(
                AuditEvent.action == action, AuditEvent.created_at >= func.now()
            )
        )
    )


# --- lawyer side ---------------------------------------------------------------------


def test_submit_needs_every_document_and_a_complete_profile(api, db) -> None:
    client, act_as = api
    user = _lawyer(db, complete=False)
    act_as(user)
    empty = client.get("/lawyer/verification").json()
    assert empty == {
        "status": "not_submitted",
        "submitted_at": None,
        "decided_at": None,
        "rejection_reason_code": None,
        "rejection_note": None,
        "documents": dict.fromkeys(DOC_KINDS, False),
    }

    resp = client.post("/lawyer/verification/submit")
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "code": "incomplete",
        "missing": [*DOC_KINDS, "full_name", "niches", "city", "bar_card_number"],
    }

    _upload_all(client)
    profile_fields = {
        "full_name": "أ. منى",
        "niches": ["labor"],
        "city": "طنطا",
        "bar_card_number": " BAR-77 ",
    }
    resp = client.patch("/lawyer/profile", json=profile_fields)
    assert resp.json()["bar_card_number"] == "BAR-77"
    resp = client.post("/lawyer/verification/submit")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "pending" and body["submitted_at"].endswith("Z")
    assert body["documents"] == dict.fromkeys(DOC_KINDS, True)
    [event] = _events(db, "verification.submitted")
    assert event.actor_id == user.id
    assert event.after == {"lawyer_profile_id": str(_profile(db, user).id)}


def test_nothing_changes_while_pending(api, db) -> None:
    client, _ = api
    _pending(api, db)
    put = client.put(
        "/lawyer/verification/documents/selfie",
        content=JPEG,
        headers={"Content-Type": "image/jpeg"},
    )
    assert put.status_code == 409
    assert put.json()["detail"] == {"code": "verification_locked", "status": "pending"}
    assert client.post("/lawyer/verification/submit").status_code == 409
    for locked in ({"bar_card_number": "OTHER"}, {"full_name": "اسم آخر"}):
        resp = client.patch("/lawyer/profile", json=locked)
        assert resp.status_code == 409, locked
        assert next(iter(locked)) in resp.json()["detail"]
    # The same values, or other fields, are fine.
    same = {"full_name": "أ. منى", "bar_card_number": "BAR-77", "bio": "نبذة"}
    assert client.patch("/lawyer/profile", json=same).status_code == 200


def test_name_is_locked_once_approved_and_free_after_rejection(api, db) -> None:
    client, act_as = api
    user, profile = _pending(api, db)
    act_as(_user(db, role="admin"))
    client.post(
        f"/admin/lawyers/{profile.id}/verification/reject",
        json={"reason_code": "mismatch_name"},
    )
    act_as(user)
    fixed = client.patch("/lawyer/profile", json={"full_name": "أ. منى أحمد"})
    assert fixed.status_code == 200  # rejected: the lawyer may correct it
    assert client.post("/lawyer/verification/submit").status_code == 200

    act_as(_user(db, role="admin"))
    client.post(f"/admin/lawyers/{profile.id}/verification/approve")
    act_as(user)
    resp = client.patch("/lawyer/profile", json={"full_name": "شخص آخر"})
    assert resp.status_code == 409
    db.expire_all()
    assert db.get(User, user.id).full_name == "أ. منى أحمد"


# --- the queue and image views -------------------------------------------------------


def test_queue_is_pending_lawyers_oldest_first(api, db) -> None:
    client, act_as = api
    _, newer = _pending(api, db, name="أ. الأحدث")
    older_user, older = _pending(api, db, name="أ. الأقدم")
    older.submitted_at = newer.submitted_at - timedelta(hours=1)
    _lawyer(db)  # not submitted: not in the queue
    db.commit()

    act_as(_user(db, role="admin"))
    queue = client.get("/admin/verification/queue?limit=100").json()
    ids = [item["profile_id"] for item in queue]
    assert ids.index(str(older.id)) < ids.index(str(newer.id))
    item = next(i for i in queue if i["profile_id"] == str(older.id))
    assert item == {
        "profile_id": str(older.id),
        "full_name": "أ. الأقدم",
        "email": older_user.email,
        "bar_card_number": "BAR-77",
        "city": "طنطا",
        "niches": ["labor"],
        "submitted_at": item["submitted_at"],
        "documents": dict.fromkeys(DOC_KINDS, True),
    }
    assert item["submitted_at"].endswith("Z")
    page = client.get("/admin/verification/queue?limit=1&offset=1").json()
    assert page == queue[1:2]


def test_every_image_view_is_audited(api, db) -> None:
    client, act_as = api
    _, profile = _pending(api, db)
    admin = _user(db, role="admin")
    act_as(admin)
    url = f"/admin/lawyers/{profile.id}/verification-docs/id_back"

    for _ in range(2):
        resp = client.get(url)
        assert resp.status_code == 200 and resp.content == JPEG
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["content-type"] == "image/jpeg"
    events = _events(db, "verification.doc_viewed")
    assert len(events) == 2
    assert all(e.actor_id == admin.id for e in events)
    assert all(
        e.after == {"lawyer_profile_id": str(profile.id), "kind": "id_back"}
        for e in events
    )

    missing_profile = client.get(
        f"/admin/lawyers/{uuid.uuid4()}/verification-docs/selfie"
    )
    assert missing_profile.status_code == 404
    other = _lawyer(db)
    missing_doc = client.get(
        f"/admin/lawyers/{_profile(db, other).id}/verification-docs/selfie"
    )
    assert missing_doc.status_code == 404
    assert len(_events(db, "verification.doc_viewed")) == 2  # 404s aren't views


# --- decisions -----------------------------------------------------------------------


def test_approve_verifies_and_only_from_pending(api, db, store) -> None:
    client, act_as = api
    user, profile = _pending(api, db)
    admin = _user(db, role="admin")
    act_as(admin)

    resp = client.post(f"/admin/lawyers/{profile.id}/verification/approve")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["verified"] is True and body["verification_status"] == "approved"
    assert body["decided_at"].endswith("Z")
    profile = _profile(db, user)
    assert (profile.verified_by, profile.verified) == (admin.id, True)
    # Purged at approval, as before SCRUM-548 (SCRUM-556 owns the timing).
    assert store.present(profile.id) == dict.fromkeys(DOC_KINDS, False)
    assert len(_events(db, "verification.approved")) == 1
    assert len(_events(db, "lawyer.verified")) == 1

    for action in ("approve", "reject"):
        again = client.post(
            f"/admin/lawyers/{profile.id}/verification/{action}",
            json={"reason_code": "unreadable_document"},
        )
        assert again.status_code == 409
        assert again.json()["detail"] == {"code": "not_pending", "status": "approved"}
    act_as(user)
    assert client.get("/lawyer/verification").json()["status"] == "approved"


def test_reject_shows_the_reason_and_the_lawyer_can_resubmit(api, db, store) -> None:
    client, act_as = api
    user, profile = _pending(api, db)
    act_as(_user(db, role="admin"))
    note = "صورة البطاقة غير واضحة، ارفعها مرة أخرى"
    resp = client.post(
        f"/admin/lawyers/{profile.id}/verification/reject",
        json={"reason_code": "unreadable_document", "note": note},
    )
    assert resp.status_code == 200
    assert resp.json()["verification_status"] == "rejected"
    assert resp.json()["verified"] is False
    [event] = _events(db, "verification.rejected")
    assert event.after == {
        "lawyer_profile_id": str(profile.id),
        "reason_code": "unreadable_document",
    }
    assert note not in str(event.before) + str(event.after)
    # Reject keeps the images (deleting them is SCRUM-556).
    assert store.present(profile.id) == dict.fromkeys(DOC_KINDS, True)

    act_as(user)
    state = client.get("/lawyer/verification").json()
    assert state["status"] == "rejected"
    assert (state["rejection_reason_code"], state["rejection_note"]) == (
        "unreadable_document",
        note,
    )
    assert state["decided_at"].endswith("Z")

    put = client.put(
        "/lawyer/verification/documents/bar_card",
        content=b"\x89PNG\r\n\x1a\nnew",
        headers={"Content-Type": "image/png"},
    )
    assert put.status_code == 200
    resubmitted = client.post("/lawyer/verification/submit").json()
    assert resubmitted["status"] == "pending"
    assert resubmitted["rejection_reason_code"] is None
    assert resubmitted["rejection_note"] is None
    assert resubmitted["decided_at"] is None


def test_an_admin_cannot_decide_on_their_own_profile(api, db) -> None:
    client, act_as = api
    _, profile = _pending(api, db)
    owner = db.get(User, profile.user_id)
    owner.role = "admin"  # an admin who also owns this lawyer profile
    db.commit()
    act_as(owner)
    for path, body in (
        ("verification/approve", None),
        ("verification/reject", {"reason_code": "mismatch_name"}),
        ("verify", None),
    ):
        resp = client.post(f"/admin/lawyers/{profile.id}/{path}", json=body)
        assert resp.status_code == 403, path
        assert resp.json()["detail"]["code"] == "self_review"
    assert _profile(db, owner).verification_status == "pending"


def test_verify_and_unverify_keep_the_status_in_step(api, db) -> None:
    client, act_as = api
    user = _lawyer(db)
    profile = _profile(db, user)
    act_as(_user(db, role="admin"))

    # The demo shortcut: verify without documents.
    verified = client.post(f"/admin/lawyers/{profile.id}/verify").json()
    assert (verified["verified"], verified["verification_status"]) == (True, "approved")
    hidden = client.post(f"/admin/lawyers/{profile.id}/unverify").json()
    assert (hidden["verified"], hidden["verification_status"]) == (
        False,
        "not_submitted",
    )
    assert hidden["submitted_at"] is None
    act_as(user)
    _upload_all(client)  # they start again
    assert client.post("/lawyer/verification/submit").json()["status"] == "pending"


def test_the_database_keeps_verified_and_status_in_step(db) -> None:
    user = _lawyer(db)
    profile = _profile(db, user)
    for changes in (
        {"verified": True},  # verified but not approved
        {"verification_status": "approved"},  # approved but not verified
        {"verification_status": "rejected"},  # rejected without a reason
        {"rejection_reason_code": "made_up"},
        {"rejection_note": "x" * 501},
    ):
        with pytest.raises(IntegrityError), db.begin_nested():
            for field, value in changes.items():
                setattr(profile, field, value)
            db.flush()
        db.expire_all()
        profile = _profile(db, user)


# --- migration and deletion ----------------------------------------------------------


def _run(db: Session, step: str) -> None:
    db.flush()
    namespace: dict = {}
    exec(compile(MIGRATION.read_text(), str(MIGRATION), "exec"), namespace)
    with Operations.context(MigrationContext.configure(db.connection())):
        namespace[step]()
    db.expire_all()


def test_migration_backfills_verified_lawyers_as_approved(db) -> None:
    approved_user, plain_user = _lawyer(db), _lawyer(db)
    approved = _profile(db, approved_user)
    approved.verified, approved.verification_status = True, "approved"
    approved.verified_at = datetime(2026, 11, 1, 10, 0)
    db.commit()
    ids = (approved.id, _profile(db, plain_user).id)

    _run(db, "downgrade")
    columns = {
        c["name"] for c in inspect(db.connection()).get_columns("lawyer_profiles")
    }
    assert "verification_status" not in columns and "rejection_note" not in columns
    _run(db, "upgrade")

    rows = dict(
        db.execute(
            text(
                "SELECT id, verification_status FROM lawyer_profiles "
                "WHERE id IN (:a, :b)"
            ),
            {"a": ids[0], "b": ids[1]},
        ).all()
    )
    assert rows == {ids[0]: "approved", ids[1]: "not_submitted"}
    assert _profile(db, approved_user).decided_at is not None


def test_deleting_a_rejected_lawyer_clears_the_review(api, db) -> None:
    client, act_as = api
    user, profile = _pending(api, db)
    act_as(_user(db, role="admin"))
    client.post(
        f"/admin/lawyers/{profile.id}/verification/reject",
        json={"reason_code": "other", "note": "ملاحظة عن المحامي"},
    )

    delete_user_personal_data(db, user_id=user.id)
    db.commit()

    profile = _profile(db, user)
    assert profile.verification_status == "not_submitted"
    assert profile.verified is False
    assert (
        profile.rejection_reason_code,
        profile.rejection_note,
        profile.submitted_at,
        profile.decided_at,
    ) == (None, None, None, None)
