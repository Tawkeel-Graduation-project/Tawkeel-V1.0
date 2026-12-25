"""Lawyer verification upload and review without a database (SCRUM-548):
the four document kinds and legacy files, upload checks, roles, the reject
body and the deletion coverage of the new columns."""

import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from services.security.deletion import PROFILE_CLEARED, PROFILE_KEPT
from services.security.verification_storage import (
    DOC_KINDS,
    MAX_VERIFICATION_DOC_BYTES,
    EncryptedVerificationStore,
)

from app.account.router import get_verification_store
from app.admin.schemas import RejectVerificationRequest
from app.auth.dependencies import get_current_user
from app.db.models import LawyerProfile, User
from app.db.session import get_db
from app.lawyer.router import UPLOADS_PER_WINDOW
from app.main import app

SECRET = "verification-storage-secret-32chars"
JPEG = b"\xff\xd8\xff\xe0" + b"j" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 64
PDF = b"%PDF-1.4\n" + b"d" * 64
EICAR = (
    b"%PDF-1.4\nX5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
)


def _store(tmp_path: Path) -> EncryptedVerificationStore:
    return EncryptedVerificationStore(root=tmp_path, secret=SECRET)


# --- the store ---------------------------------------------------------------------


def test_every_kind_is_stored_encrypted_and_replaced(tmp_path) -> None:
    store, pid = _store(tmp_path), uuid.uuid4()
    assert DOC_KINDS == ("bar_card", "id_front", "id_back", "selfie")
    for kind in DOC_KINDS:
        path = store.save(pid, kind, JPEG)
        assert JPEG not in path.read_bytes()
    assert store.present(pid) == dict.fromkeys(DOC_KINDS, True)
    store.save(pid, "selfie", PNG)  # replace
    assert store.load(pid, "selfie") == PNG
    assert sorted(p.name for p in (tmp_path / str(pid)).iterdir()) == sorted(
        f"{k}.enc" for k in DOC_KINDS
    )  # no .tmp left behind
    with pytest.raises(ValueError):
        store.save(pid, "id_card", JPEG)


def test_a_legacy_id_card_file_is_read_as_the_front_and_replaced(tmp_path) -> None:
    store, pid = _store(tmp_path), uuid.uuid4()
    legacy = store.save(pid, "id_front", JPEG).with_name("id_card.enc")
    (tmp_path / str(pid) / "id_front.enc").rename(legacy)

    assert store.exists(pid, "id_front") and store.load(pid, "id_front") == JPEG
    assert store.present(pid)["id_front"] is True

    store.save(pid, "id_front", PNG)
    assert not legacy.exists()
    assert store.load(pid, "id_front") == PNG


def test_purge_removes_every_kind_and_legacy_files(tmp_path) -> None:
    store, pid = _store(tmp_path), uuid.uuid4()
    for kind in DOC_KINDS:
        store.save(pid, kind, JPEG)
    (tmp_path / str(pid) / "id_card.enc").write_bytes(b"old")
    assert store.purge_profile(pid) == 5
    assert list(tmp_path.rglob("*")) == []


# --- deletion coverage -------------------------------------------------------------


def test_deletion_covers_every_lawyer_profile_column() -> None:
    columns = set(LawyerProfile.__table__.columns.keys())
    assert set(PROFILE_CLEARED) | set(PROFILE_KEPT) == columns
    assert not set(PROFILE_CLEARED) & set(PROFILE_KEPT)
    assert "rejection_note" in PROFILE_CLEARED  # free text about the lawyer


# --- reject body -------------------------------------------------------------------


def test_reject_body_rules() -> None:
    ok = RejectVerificationRequest(reason_code="mismatch_name", note="  الاسم مختلف \n")
    assert ok.note == "الاسم مختلف"
    assert RejectVerificationRequest(reason_code="invalid_bar_card").note is None
    for bad in (
        {"reason_code": "other"},  # other needs a note
        {"reason_code": "other", "note": "   "},
        {"reason_code": "nope"},
        {"reason_code": "unreadable_document", "note": "x" * 501},
        {"reason_code": "unreadable_document", "note": "bad\x07char"},
        {"reason_code": "unreadable_document", "verified": True},
    ):
        with pytest.raises(ValidationError):
            RejectVerificationRequest.model_validate(bad)


# --- upload endpoint (database mocked) ---------------------------------------------


def _user(role: str) -> User:
    return User(
        id=uuid.uuid4(), email=f"{role}@example.com", role=role, password_hash="h"
    )


@pytest.fixture
def lawyer_api(tmp_path):
    lawyer = _user("lawyer")
    profile = LawyerProfile(
        id=uuid.uuid4(),
        user_id=lawyer.id,
        verified=False,
        verification_status="not_submitted",
    )
    db = MagicMock()
    db.scalar.return_value = profile
    store = _store(tmp_path)
    acting = {"user": lawyer}
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: acting["user"]
    app.dependency_overrides[get_verification_store] = lambda: store
    try:
        with TestClient(app) as client:
            yield client, profile, store, acting
    finally:
        app.dependency_overrides.clear()


def _put(client, kind, body, content_type="image/jpeg"):
    return client.put(
        f"/lawyer/verification/documents/{kind}",
        content=body,
        headers={"Content-Type": content_type},
    )


@pytest.mark.parametrize(
    ("kind", "body", "content_type"),
    [
        ("bar_card", JPEG, "image/jpeg"),
        ("id_front", PNG, "image/png"),
        ("id_back", PDF, "application/pdf"),
        ("selfie", JPEG, "image/jpeg; charset=binary"),
    ],
)
def test_upload_each_kind(lawyer_api, kind, body, content_type) -> None:
    client, profile, store, _ = lawyer_api
    resp = _put(client, kind, body, content_type)
    assert resp.status_code == 200, resp.text
    assert resp.json()["documents"][kind] is True
    assert resp.json()["status"] == "not_submitted"
    assert store.load(profile.id, kind) == body


@pytest.mark.parametrize(
    ("body", "content_type", "status", "code"),
    [
        (JPEG, "image/gif", 415, "unsupported_type"),
        (JPEG, "text/html", 415, "unsupported_type"),
        (
            b"\xff\xd8\xff" + b"a" * MAX_VERIFICATION_DOC_BYTES,
            "image/jpeg",
            413,
            "too_large",
        ),
        (b"<html>not an image</html>", "image/jpeg", 422, "invalid_document"),
        (b"", "image/png", 422, "invalid_document"),
        (EICAR, "application/pdf", 422, "invalid_document"),  # the malware hook
    ],
)
def test_upload_refuses_bad_files(lawyer_api, body, content_type, status, code) -> None:
    client, profile, store, _ = lawyer_api
    resp = _put(client, "bar_card", body, content_type)
    assert resp.status_code == status
    assert resp.json()["detail"]["code"] == code
    assert "message_ar" in resp.json()["detail"]
    assert not store.exists(profile.id, "bar_card")


def test_upload_is_rate_limited(lawyer_api) -> None:
    client, *_ = lawyer_api
    for _ in range(UPLOADS_PER_WINDOW):
        assert _put(client, "selfie", JPEG).status_code == 200
    resp = _put(client, "selfie", JPEG)
    assert resp.status_code == 429
    assert resp.json()["detail"]["code"] == "rate_limited"
    assert int(resp.headers["Retry-After"]) >= 1


@pytest.mark.parametrize("status", ["pending", "approved"])
def test_upload_is_blocked_while_pending_or_approved(lawyer_api, status) -> None:
    client, profile, store, _ = lawyer_api
    profile.verification_status = status
    resp = _put(client, "selfie", JPEG)
    assert resp.status_code == 409
    assert resp.json()["detail"] == {"code": "verification_locked", "status": status}
    assert not store.exists(profile.id, "selfie")


def test_unknown_kind_is_422(lawyer_api) -> None:
    client, *_ = lawyer_api
    assert _put(client, "id_card", JPEG).status_code == 422


def test_the_lawyer_can_never_read_an_image_back(lawyer_api) -> None:
    client, profile, store, _ = lawyer_api
    store.save(profile.id, "id_front", JPEG)
    assert client.get("/lawyer/verification/documents/id_front").status_code == 405
    admin_url = f"/admin/lawyers/{profile.id}/verification-docs/id_front"
    assert client.get(admin_url).status_code == 403
    state = client.get("/lawyer/verification").json()
    assert state["documents"]["id_front"] is True
    assert JPEG.decode("latin-1") not in str(state)


# --- roles ---------------------------------------------------------------------------

PID = uuid.uuid4()
LAWYER_ROUTES = [
    ("GET", "/lawyer/verification"),
    ("PUT", "/lawyer/verification/documents/selfie"),
    ("POST", "/lawyer/verification/submit"),
]
ADMIN_ROUTES = [
    ("GET", "/admin/verification/queue"),
    ("GET", f"/admin/lawyers/{PID}/verification-docs/selfie"),
    ("POST", f"/admin/lawyers/{PID}/verification/approve"),
    ("POST", f"/admin/lawyers/{PID}/verification/reject"),
]


@pytest.mark.parametrize(("method", "path"), LAWYER_ROUTES + ADMIN_ROUTES)
def test_no_login_is_401(method, path) -> None:
    with TestClient(app) as client:
        assert client.request(method, path).status_code == 401


@pytest.mark.parametrize(
    ("role", "routes"),
    [
        ("client", LAWYER_ROUTES),
        ("admin", LAWYER_ROUTES),
        ("client", ADMIN_ROUTES),
        ("lawyer", ADMIN_ROUTES),
    ],
)
def test_other_roles_are_403(role, routes) -> None:
    app.dependency_overrides[get_current_user] = lambda: _user(role)
    app.dependency_overrides[get_db] = lambda: MagicMock()
    try:
        with TestClient(app) as client:
            for method, path in routes:
                resp = client.request(
                    method,
                    path,
                    content=JPEG,
                    headers={"Content-Type": "image/jpeg"},
                )
                assert resp.status_code == 403, (role, method, path)
    finally:
        app.dependency_overrides.clear()
