"""Tests for encrypted verification storage & purge (SCRUM-497/547/556/557/561)."""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from services.lawyers.profile import set_verified
from services.security.deletion import delete_user_personal_data
from services.security.verification_storage import (
    EncryptedVerificationStore,
    VerificationStorageError,
    open_bytes,
    seal_bytes,
)

from app.auth.dependencies import get_current_user
from app.db.models import LawyerProfile, User
from app.legal.dependencies import require_consent
from app.main import app


def test_encrypted_verification_store_encrypts_and_purges(tmp_path: Path) -> None:
    store = EncryptedVerificationStore(
        root=tmp_path,
        secret="verification-storage-secret-32chars",
    )
    profile_id = uuid.uuid4()
    id_bytes = b"\xff\xd8\xff\xe0FAKE-ID-CARD-IMAGE-DATA"
    selfie_bytes = b"\x89PNG\r\n\x1a\nFAKE-SELFIE-IMAGE-DATA"

    id_path = store.save(profile_id, "id_card", id_bytes)
    selfie_path = store.save(profile_id, "selfie", selfie_bytes)

    assert id_bytes not in id_path.read_bytes()
    assert selfie_bytes not in selfie_path.read_bytes()
    assert store.load(profile_id, "id_card") == id_bytes
    assert store.load(profile_id, "selfie") == selfie_bytes

    # Tampered file fails authentication.
    blob = bytearray(seal_bytes(id_bytes, secret="verification-storage-secret-32chars"))
    blob[-1] ^= 0xFF
    with pytest.raises(VerificationStorageError):
        open_bytes(bytes(blob), secret="verification-storage-secret-32chars")

    # Purge overwrites and removes both files (SCRUM-557).
    removed = store.purge_profile(profile_id)
    assert removed == 2
    assert not id_path.exists()
    assert not selfie_path.exists()
    assert not store.exists(profile_id, "id_card")
    assert not store.exists(profile_id, "selfie")
    assert list(tmp_path.rglob("*")) == []


def test_admin_only_access_to_verification_docs(tmp_path: Path) -> None:
    profile_id = uuid.uuid4()
    store = EncryptedVerificationStore(
        root=tmp_path,
        secret="verification-storage-secret-32chars",
    )
    store.save(profile_id, "id_card", b"secret-id-bytes")

    app.dependency_overrides[require_consent] = lambda: None
    try:
        client = TestClient(app)

        # Non-admin (lawyer/client) gets 403.
        app.dependency_overrides[get_current_user] = lambda: User(
            id=uuid.uuid4(),
            email="lawyer@example.com",
            role="lawyer",
            password_hash="h",
        )
        forbidden = client.get(f"/admin/lawyers/{profile_id}/verification-docs/id_card")
        assert forbidden.status_code == 403

        # Admin can read decrypted bytes before decision.
        app.dependency_overrides[get_current_user] = lambda: User(
            id=uuid.uuid4(), email="admin@example.com", role="admin", password_hash="h"
        )
        with patch("app.admin.router.EncryptedVerificationStore", return_value=store):
            ok = client.get(f"/admin/lawyers/{profile_id}/verification-docs/id_card")
            assert ok.status_code == 200
            assert ok.content == b"secret-id-bytes"

            # After purge, admin gets 404.
            store.purge_profile(profile_id)
            gone = client.get(f"/admin/lawyers/{profile_id}/verification-docs/id_card")
            assert gone.status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_set_verified_records_decision_metadata_and_purges_images(
    tmp_path: Path,
) -> None:
    profile_id = uuid.uuid4()
    user_id = uuid.uuid4()
    admin_id = uuid.uuid4()

    store = EncryptedVerificationStore(
        root=tmp_path,
        secret="verification-storage-secret-32chars",
    )
    store.save(profile_id, "id_card", b"id-bytes")
    store.save(profile_id, "selfie", b"selfie-bytes")

    profile = LawyerProfile(
        id=profile_id,
        user_id=user_id,
        niches=["civil"],
        city="Cairo",
        verified=False,
        bar_card_number="BAR-12345",
    )
    user = SimpleNamespace(id=user_id, full_name="أحمد محمود", email="a@example.com")

    db = MagicMock()
    db.execute.return_value.first.return_value = (profile, user)

    with (
        patch(
            "services.lawyers.profile.EncryptedVerificationStore", return_value=store
        ),
        patch("services.lawyers.profile.log_event"),
    ):
        updated, _ = set_verified(db, profile_id, True, actor_id=admin_id)

    assert updated.verified is True
    assert updated.verified_at is not None
    assert updated.verified_by == admin_id
    assert updated.bar_card_number == "BAR-12345"
    assert not store.exists(profile_id, "id_card")
    assert not store.exists(profile_id, "selfie")


def test_delete_user_personal_data_covers_redaction_placeholders(
    tmp_path: Path,
) -> None:
    user_id = uuid.uuid4()
    profile_id = uuid.uuid4()
    conv_id = uuid.uuid4()
    case_id = uuid.uuid4()
    store = EncryptedVerificationStore(
        root=tmp_path,
        secret="verification-storage-secret-32chars",
    )
    store.save(profile_id, "id_card", b"id-bytes")

    db = MagicMock()
    db.scalars.side_effect = [
        SimpleNamespace(all=lambda: [conv_id]),  # conversations
        SimpleNamespace(all=lambda: []),  # requests
        SimpleNamespace(all=lambda: [case_id]),  # cases
    ]
    db.scalar.return_value = LawyerProfile(id=profile_id, user_id=user_id)
    db.execute.return_value.rowcount = 1

    counts = delete_user_personal_data(db, user_id=user_id, verification_store=store)
    assert counts["redaction_placeholders"] == 2
    assert counts["verification_files"] == 1
    assert counts["users"] == 1
    assert not store.exists(profile_id, "id_card")
