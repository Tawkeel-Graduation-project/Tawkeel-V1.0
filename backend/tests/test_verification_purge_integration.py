"""Verification images are deleted after the decision (SCRUM-556), against
PostgreSQL and real encrypted files in a temporary store.

Approval purges after its commit (a failed commit keeps everything);
rejection keeps the images for the retention window; the purge job deletes
approved leftovers, expired rejections, deleted users' images and orphans,
never pending or not-yet-submitted uploads.
"""

import logging
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from services.audit.timeline import SYSTEM_ACTOR_ID
from services.lawyers.verification_purge import purge_verification_documents
from services.security.deletion import delete_user_personal_data
from services.security.verification_storage import (
    DOC_KINDS,
    EncryptedVerificationStore,
)
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.orm import Session

from app.account.router import get_verification_store
from app.auth.dependencies import get_current_user
from app.db.models import AuditEvent, Document, LawyerProfile, User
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

from test_lawyer_verification_integration import (  # noqa: E402
    JPEG,
    _lawyer,
    _profile,
    _upload_all,
)
from test_request_send_integration import _user  # noqa: E402

DAYS = 14
ALL_ON_FILE = dict.fromkeys(DOC_KINDS, True)
NONE_ON_FILE = dict.fromkeys(DOC_KINDS, False)
PURGED = "verification.documents_purged"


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
    return EncryptedVerificationStore(
        root=tmp_path, secret="verification-storage-secret-32chars"
    )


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


def _submitted(api, db) -> tuple[User, LawyerProfile]:
    client, act_as = api
    user = _lawyer(db)
    act_as(user)
    _upload_all(client)
    assert client.post("/lawyer/verification/submit").status_code == 200
    return user, _profile(db, user)


def _save_all(store, profile_id) -> None:
    for kind in DOC_KINDS:
        store.save(profile_id, kind, JPEG)


def _run(db, store, *, now=None, dry_run=False) -> dict[str, int]:
    return purge_verification_documents(
        db,
        store,
        now=now or datetime.now(UTC),
        retention_days=DAYS,
        dry_run=dry_run,
    )


def _purge_events(db) -> list[AuditEvent]:
    db.expire_all()
    # now() is the test transaction's start: other runs' committed events
    # are left out.
    return list(
        db.scalars(
            select(AuditEvent).where(
                AuditEvent.action == PURGED, AuditEvent.created_at >= func.now()
            )
        )
    )


# --- decisions ---------------------------------------------------------------------


def test_approve_purges_only_after_its_commit(api, db, store, monkeypatch) -> None:
    client, act_as = api
    user, profile = _submitted(api, db)
    act_as(_user(db, role="admin"))

    real_commit = db.commit

    def failing_commit():
        raise RuntimeError("the database went away")

    monkeypatch.setattr(db, "commit", failing_commit)
    with pytest.raises(RuntimeError):
        client.post(f"/admin/lawyers/{profile.id}/verification/approve")
    monkeypatch.setattr(db, "commit", real_commit)

    assert store.present(profile.id) == ALL_ON_FILE  # nothing lost
    assert _profile(db, user).verification_status == "pending"

    resp = client.post(f"/admin/lawyers/{profile.id}/verification/approve")
    assert resp.status_code == 200
    assert store.present(profile.id) == NONE_ON_FILE
    assert store.entries() == []


def test_verify_purges_and_a_no_op_unverify_keeps_uploads(api, db, store) -> None:
    client, act_as = api
    _, pending = _submitted(api, db)
    act_as(_user(db, role="admin"))

    # Unverifying a pending lawyer changes nothing, so their uploads stay.
    assert client.post(f"/admin/lawyers/{pending.id}/unverify").status_code == 200
    assert store.present(pending.id) == ALL_ON_FILE

    assert client.post(f"/admin/lawyers/{pending.id}/verify").status_code == 200
    assert store.present(pending.id) == NONE_ON_FILE

    # Anything left (here: put back by hand) goes when they are unverified.
    _save_all(store, pending.id)
    assert client.post(f"/admin/lawyers/{pending.id}/unverify").status_code == 200
    assert store.present(pending.id) == NONE_ON_FILE


# --- rejection and the retention window ---------------------------------------


def test_rejected_images_stay_for_the_window_then_the_job_deletes_them(
    api, db, store
) -> None:
    client, act_as = api
    user, profile = _submitted(api, db)
    act_as(_user(db, role="admin"))
    client.post(
        f"/admin/lawyers/{profile.id}/verification/reject",
        json={"reason_code": "unreadable_document"},
    )
    act_as(user)
    state = client.get("/lawyer/verification").json()
    decided = datetime.fromisoformat(state["decided_at"])
    expires = datetime.fromisoformat(state["documents_expire_at"])
    assert expires - decided == timedelta(days=DAYS)
    assert state["documents"] == ALL_ON_FILE

    assert _run(db, store, now=decided + timedelta(days=DAYS - 1)) == {}
    assert store.present(profile.id) == ALL_ON_FILE

    counts = _run(db, store, now=decided + timedelta(days=DAYS, seconds=1))
    assert counts == {"document_rows": 0, "files": 4, "profiles_rejected_expired": 1}
    state = client.get("/lawyer/verification").json()
    assert state["status"] == "rejected"
    assert state["documents"] == NONE_ON_FILE  # everything must be uploaded again
    assert client.post("/lawyer/verification/submit").json()["detail"]["missing"][
        :4
    ] == list(DOC_KINDS)


def test_resubmitting_stops_the_clock(api, db, store) -> None:
    client, act_as = api
    user, profile = _submitted(api, db)
    act_as(_user(db, role="admin"))
    client.post(
        f"/admin/lawyers/{profile.id}/verification/reject",
        json={"reason_code": "selfie_mismatch"},
    )
    act_as(user)
    client.put(
        "/lawyer/verification/documents/selfie",
        content=JPEG,
        headers={"Content-Type": "image/jpeg"},
    )
    resubmitted = client.post("/lawyer/verification/submit").json()
    assert resubmitted["status"] == "pending"
    assert resubmitted["documents_expire_at"] is None

    far_future = datetime.now(UTC) + timedelta(days=365)
    assert _run(db, store, now=far_future) == {}
    assert store.present(profile.id) == ALL_ON_FILE


# --- the job ---------------------------------------------------------------------


def test_the_job_purges_leftovers_deleted_users_and_orphans(api, db, store) -> None:
    client, act_as = api
    # Approved, with files left behind (e.g. the delete after commit failed).
    approved_user = _lawyer(db)
    approved = _profile(db, approved_user)
    approved.verified, approved.verification_status = True, "approved"
    db.commit()
    _save_all(store, approved.id)
    # A lawyer who deleted their data, before the files were removed.
    deleted_user, deleted = _submitted(api, db)
    delete_user_personal_data(db, user_id=deleted_user.id)
    db.commit()
    # A folder for a profile that doesn't exist, and a file the store never
    # wrote: the folder goes, the stray file is left alone (SCRUM-556 safety).
    ghost = uuid.uuid4()
    _save_all(store, ghost)
    (store._root / "stray.bin").write_bytes(b"x")
    # Pending: kept, except a half-written file and a row with no file.
    pending_user, pending = _submitted(api, db)
    (store._root / str(pending.id) / "selfie.tmp").write_bytes(b"half")
    db.add_all(
        [
            Document(owner_id=pending_user.id, type="verification_id"),  # file exists
            Document(owner_id=approved_user.id, type="verification_selfie"),
        ]
    )
    db.commit()
    # Not submitted yet, uploads in progress: untouched.
    draft_user = _lawyer(db)
    draft = _profile(db, draft_user)
    store.save(draft.id, "bar_card", JPEG)

    dry = _run(db, store, dry_run=True)
    assert dry == {
        "document_rows": 1,
        "files": 4 + 4 + 4 + 1,
        "profiles_approved": 1,
        "profiles_deleted": 1,
        "profiles_orphan": 2,  # the ghost folder, the .tmp
        "unknown_skipped": 1,  # stray.bin: not the store's, never deleted
    }
    assert store.present(approved.id) == ALL_ON_FILE  # dry run: nothing changed
    assert (store._root / "stray.bin").exists()
    assert _purge_events(db) == []

    assert _run(db, store) == dry
    for profile_id in (approved.id, deleted.id, ghost):
        assert not (store._root / str(profile_id)).exists()
    assert (store._root / "stray.bin").read_bytes() == b"x"
    assert store.present(pending.id) == ALL_ON_FILE
    assert not (store._root / str(pending.id) / "selfie.tmp").exists()
    assert store.present(draft.id)["bar_card"] is True
    rows = db.scalars(
        select(Document.type).where(
            Document.owner_id.in_([pending_user.id, approved_user.id])
        )
    ).all()
    assert rows == ["verification_id"]  # the pending lawyer's row with a file

    events = _purge_events(db)
    by_profile = {e.after["lawyer_profile_id"]: e.after for e in events}
    assert by_profile == {
        str(approved.id): {
            "lawyer_profile_id": str(approved.id),
            "reason": "approved",
            "files": 4,
            "document_rows": 1,
        },
        str(deleted.id): {
            "lawyer_profile_id": str(deleted.id),
            "reason": "deleted",
            "files": 4,
            "document_rows": 0,
        },
        str(ghost): {
            "lawyer_profile_id": str(ghost),
            "reason": "orphan",
            "files": 4,
            "document_rows": 0,
        },
        str(pending.id): {
            "lawyer_profile_id": str(pending.id),
            "reason": "orphan",
            "files": 1,
            "document_rows": 0,
        },
    }
    assert all(e.actor_id == SYSTEM_ACTOR_ID and e.before is None for e in events)

    # Idempotent: a second run finds nothing and logs nothing (the stray file
    # is still only counted).
    assert _run(db, store) == {"unknown_skipped": 1}
    assert len(_purge_events(db)) == len(events)


def test_pending_and_draft_uploads_are_never_touched(api, db, store) -> None:
    _, pending = _submitted(api, db)
    draft = _profile(db, _lawyer(db))
    store.save(draft.id, "selfie", JPEG)
    far_future = datetime.now(UTC) + timedelta(days=3650)
    assert _run(db, store, now=far_future) == {}
    assert store.present(pending.id) == ALL_ON_FILE
    assert store.present(draft.id)["selfie"] is True
    assert _purge_events(db) == []


def test_a_draft_keeps_its_upload_but_loses_a_row_without_a_file(db, store) -> None:
    user = _lawyer(db)
    draft = _profile(db, user)
    store.save(draft.id, "selfie", JPEG)
    db.add_all(
        [
            Document(owner_id=user.id, type="verification_selfie"),  # has its file
            Document(owner_id=user.id, type="verification_id"),  # its file is gone
        ]
    )
    db.commit()

    assert _run(db, store) == {
        "document_rows": 1,
        "files": 0,
        "profiles_orphan": 1,
    }
    assert store.present(draft.id)["selfie"] is True
    rows = db.scalars(select(Document.type).where(Document.owner_id == user.id))
    assert list(rows) == ["verification_selfie"]
    [event] = _purge_events(db)
    assert event.after == {
        "lawyer_profile_id": str(draft.id),
        "reason": "orphan",
        "files": 0,
        "document_rows": 1,
    }


def test_the_job_never_deletes_what_the_store_did_not_write(
    api, db, store, caplog, monkeypatch
) -> None:
    """SCRUM-556 safety: with VERIFICATION_STORAGE_DIR pointing at a folder
    that holds other things, only the store's own files go."""
    approved_user = _lawyer(db)
    approved = _profile(db, approved_user)
    approved.verified, approved.verification_status = True, "approved"
    db.commit()
    _save_all(store, approved.id)
    folder = store._root / str(approved.id)
    (folder / "notes.txt").write_bytes(b"keep")  # inside a profile folder
    (folder / "sub").mkdir()  # a folder the store never makes
    (store._root / "backups").mkdir()
    (store._root / "backups" / "db.dump").write_bytes(b"keep")
    (store._root / "README").write_bytes(b"keep")
    (store._root / str(uuid.uuid4())).write_bytes(b"keep")  # a UUID-named file

    logger = "services.lawyers.verification_purge"
    # alembic's fileConfig (run by migration tests) disables existing loggers.
    monkeypatch.setattr(logging.getLogger(logger), "disabled", False)
    with caplog.at_level(logging.WARNING, logger=logger):
        counts = _run(db, store)
    assert counts == {
        "document_rows": 0,
        "files": 4,
        "profiles_approved": 1,
        "unknown_skipped": 5,  # notes.txt, sub/, backups/, README, the file
    }
    assert "skipped 5 unknown entries" in caplog.text
    assert store.present(approved.id) == {k: False for k in ALL_ON_FILE}
    assert (folder / "notes.txt").read_bytes() == b"keep"
    assert (folder / "sub").is_dir()
    assert (store._root / "backups" / "db.dump").read_bytes() == b"keep"
    assert (store._root / "README").read_bytes() == b"keep"
