"""Tests for encrypted verification storage & purge (SCRUM-497/547/556/557).

Deleting a user's data (SCRUM-560/561) is tested against a real database in
test_data_deletion_integration.py.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from services.lawyers.profile import set_verified
from services.security.verification_storage import (
    MAX_VERIFICATION_DOC_BYTES,
    EncryptedVerificationStore,
    VerificationStorageError,
    open_bytes,
    seal_bytes,
    validate_verification_document,
)

from app.account.router import get_verification_store
from app.auth.dependencies import get_current_user
from app.db.models import LawyerProfile, User
from app.db.session import get_db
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

    id_path = store.save(profile_id, "id_front", id_bytes)
    selfie_path = store.save(profile_id, "selfie", selfie_bytes)

    assert id_bytes not in id_path.read_bytes()
    assert selfie_bytes not in selfie_path.read_bytes()
    assert store.load(profile_id, "id_front") == id_bytes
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
    assert not store.exists(profile_id, "id_front")
    assert not store.exists(profile_id, "selfie")
    assert list(tmp_path.rglob("*")) == []


def test_admin_only_access_to_verification_docs(tmp_path: Path) -> None:
    profile_id = uuid.uuid4()
    store = EncryptedVerificationStore(
        root=tmp_path,
        secret="verification-storage-secret-32chars",
    )
    store.save(profile_id, "id_front", b"\xff\xd8\xff\xe0secret-id-bytes")
    db = MagicMock()
    db.get.return_value = LawyerProfile(id=profile_id, user_id=uuid.uuid4())

    app.dependency_overrides[require_consent] = lambda: None
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_verification_store] = lambda: store
    try:
        client = TestClient(app)
        url = f"/admin/lawyers/{profile_id}/verification-docs/id_front"

        # Non-admin (lawyer/client) gets 403.
        app.dependency_overrides[get_current_user] = lambda: User(
            id=uuid.uuid4(),
            email="lawyer@example.com",
            role="lawyer",
            password_hash="h",
        )
        assert client.get(url).status_code == 403

        # Admin can read decrypted bytes before decision; the view is logged.
        app.dependency_overrides[get_current_user] = lambda: User(
            id=uuid.uuid4(), email="admin@example.com", role="admin", password_hash="h"
        )
        with patch("services.lawyers.verification.log_event") as log:
            ok = client.get(url)
            assert ok.status_code == 200
            assert ok.content == b"\xff\xd8\xff\xe0secret-id-bytes"
            assert ok.headers["cache-control"] == "no-store"
            assert ok.headers["content-type"] == "image/jpeg"
            assert log.call_count == 1

            # After purge, admin gets 404 and nothing is logged.
            store.purge_profile(profile_id)
            assert client.get(url).status_code == 404
            assert log.call_count == 1
    finally:
        app.dependency_overrides.clear()


def test_set_verified_records_decision_and_leaves_files_to_the_caller(
    tmp_path: Path,
) -> None:
    profile_id = uuid.uuid4()
    user_id = uuid.uuid4()
    admin_id = uuid.uuid4()

    store = EncryptedVerificationStore(
        root=tmp_path,
        secret="verification-storage-secret-32chars",
    )
    store.save(profile_id, "id_front", b"\xff\xd8\xff\xe0id-bytes")
    store.save(profile_id, "selfie", b"\x89PNG\r\n\x1a\nselfie-bytes")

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

    with patch("services.lawyers.profile.log_event"):
        updated, _ = set_verified(db, profile_id, True, actor_id=admin_id)

    assert updated.verified is True
    assert updated.verified_at is not None
    assert updated.verified_by == admin_id
    assert updated.bar_card_number == "BAR-12345"
    # Only the Document rows go inside the transaction; the files are removed
    # by the caller after its commit (SCRUM-556).
    assert db.execute.call_count == 2  # the locked select, the row delete
    assert store.exists(profile_id, "id_front")
    assert store.exists(profile_id, "selfie")


def test_verification_crypto_never_falls_back_to_jwt_and_validates_documents(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("VERIFICATION_ENCRYPTION_KEY", raising=False)
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        with pytest.raises(
            VerificationStorageError, match="VERIFICATION_ENCRYPTION_KEY"
        ):
            seal_bytes(b"\x89PNG\r\n\x1a\nvalid")
    finally:
        get_settings.cache_clear()

    # Rotating JWT_SECRET_KEY must not break verification document decryption.
    monkeypatch.setenv(
        "VERIFICATION_ENCRYPTION_KEY",
        "test_verification_encryption_key_at_least_32_chars_sep",
    )
    get_settings.cache_clear()
    sealed = seal_bytes(b"\xff\xd8\xff\xe0jpeg-bytes")
    monkeypatch.setenv(
        "JWT_SECRET_KEY", "rotated_jwt_secret_key_completely_different_99"
    )
    get_settings.cache_clear()
    try:
        assert open_bytes(sealed) == b"\xff\xd8\xff\xe0jpeg-bytes"
    finally:
        get_settings.cache_clear()

    # Upload validation rejects empty, oversized, non-document, and EICAR malware bytes
    # directly AND when invoked through EncryptedVerificationStore.save().
    validate_verification_document(b"\x89PNG\r\n\x1a\nvalid-png")
    store = EncryptedVerificationStore(
        root=tmp_path, secret="verification-storage-secret-32chars"
    )
    pid = uuid.uuid4()
    eicar = (
        b"%PDF-1.4\n"
        b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
    )
    for bad_payload, msg in (
        (b"", "empty"),
        (b"\x89PNG\r\n\x1a\n" + b"a" * MAX_VERIFICATION_DOC_BYTES, "5 MiB"),
        (b"<html>not an image</html>", "signature"),
        (eicar, "malware"),
    ):
        with pytest.raises(VerificationStorageError, match=msg):
            validate_verification_document(bad_payload)
        with pytest.raises(VerificationStorageError, match=msg):
            store.save(pid, "id_front", bad_payload)
    assert not store.exists(pid, "id_front")


def test_open_bytes_rejects_legacy_twkdoc1_format(monkeypatch) -> None:
    import hashlib
    import hmac

    def _make_legacy_blob(data: bytes, raw_secret: str) -> bytes:
        magic = b"TWKDOC1:"
        nonce = b"\x02" * 16
        master = hmac.new(
            raw_secret.encode("utf-8"), b"tawkeel:verification:docs:v1", hashlib.sha256
        ).digest()
        enc_key = hmac.new(master, b"enc:" + nonce, hashlib.sha256).digest()
        mac_key = hmac.new(master, b"mac:" + nonce, hashlib.sha256).digest()
        stream = hashlib.sha256(enc_key + nonce + (0).to_bytes(8, "big")).digest()[
            : len(data)
        ]
        ct = bytes(a ^ b for a, b in zip(data, stream))
        mac = hmac.new(mac_key, magic + nonce + ct, hashlib.sha256).digest()
        return magic + nonce + mac + ct

    payload = b"\xff\xd8\xff\xe0legacy-id"
    red_secret = "legacy_redaction_key_for_verification_32chars"
    jwt_secret = "legacy_jwt_secret_used_for_verification_32chars"

    monkeypatch.setenv(
        "VERIFICATION_ENCRYPTION_KEY", "new_verif_key_at_least_32_chars_00"
    )
    monkeypatch.setenv("REDACTION_ENCRYPTION_KEY", red_secret)
    monkeypatch.setenv("JWT_SECRET_KEY", jwt_secret)
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        with pytest.raises(
            VerificationStorageError, match="Invalid encrypted verification document"
        ):
            open_bytes(_make_legacy_blob(payload, red_secret))
        with pytest.raises(
            VerificationStorageError, match="Invalid encrypted verification document"
        ):
            open_bytes(_make_legacy_blob(payload, jwt_secret))
    finally:
        get_settings.cache_clear()


def test_app_refuses_to_start_without_verification_key(monkeypatch) -> None:
    import app.main as app_main
    from app.core.config import Settings, get_settings

    monkeypatch.delenv("VERIFICATION_ENCRYPTION_KEY", raising=False)
    get_settings.cache_clear()
    orig_settings = app_main.settings
    app_main.settings = Settings(
        _env_file=None,
        database_url="postgresql://test_user:test_password@localhost/test_database",
        jwt_secret_key="abcdefgh" * 4,
        llm_provider="mock",
        model_warmup=False,
    )
    try:
        with pytest.raises(
            VerificationStorageError, match="VERIFICATION_ENCRYPTION_KEY"
        ):
            with TestClient(app):
                pass
    finally:
        app_main.settings = orig_settings
        get_settings.cache_clear()
