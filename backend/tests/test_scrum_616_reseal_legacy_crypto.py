"""Tests for legacy v1:/TWKDOC1: re-seal migration and fallback removal (SCRUM-616)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from services.llm.redaction.crypto import (
    RedactionCryptoError,
    hmac_lookup_key,
    open_value,
    seal_value,
)
from services.llm.redaction.labels import EntityType
from services.llm.redaction.normalize import normalize
from services.security.verification_storage import (
    VerificationStorageError,
    open_bytes,
    seal_bytes,
)

from app.db.models import RedactionPlaceholder
from scripts.reseal_legacy_crypto import (
    main as reseal_main,
)
from scripts.reseal_legacy_crypto import (
    reseal_redaction_placeholders,
    reseal_verification_files,
)


def _make_legacy_v1(secret_text: str, raw_key: str) -> str:
    prefix = b"v1:"
    nonce = b"\x01" * 16
    master = hmac.new(
        raw_key.encode("utf-8"), b"tawkeel:redaction:enc:v1", hashlib.sha256
    ).digest()
    enc_key = hmac.new(master, b"enc:" + nonce, hashlib.sha256).digest()
    mac_key = hmac.new(master, b"mac:" + nonce, hashlib.sha256).digest()
    pt = secret_text.encode("utf-8")
    stream = hashlib.sha256(enc_key + nonce + (0).to_bytes(8, "big")).digest()[
        : len(pt)
    ]
    ct = bytes(a ^ b for a, b in zip(pt, stream))
    mac = hmac.new(mac_key, prefix + nonce + ct, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(prefix + nonce + mac + ct).decode("ascii")


def _make_legacy_twkdoc1(data: bytes, raw_secret: str) -> bytes:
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


class _FakeScalars:
    def __init__(self, rows: list[RedactionPlaceholder]) -> None:
        self._rows = rows

    def all(self) -> list[RedactionPlaceholder]:
        return list(self._rows)


class _FakePlaceholderSession:
    """Minimal synchronous Session fake for testing placeholder re-sealing."""

    def __init__(self, rows: list[RedactionPlaceholder]) -> None:
        self.rows = list(rows)
        self.committed = False
        self.rolled_back = False

    def scalars(self, _stmt) -> _FakeScalars:
        ordered = sorted(self.rows, key=lambda r: (r.created_at, r.id))
        return _FakeScalars(ordered)

    def scalar(self, _stmt) -> RedactionPlaceholder | None:
        # Duplicate detection in reseal_redaction_placeholders also checks seen_keys;
        # return None unless rows already contain a matching persisted row.
        return None

    def delete(self, row: RedactionPlaceholder) -> None:
        self.rows.remove(row)

    def flush(self) -> None:
        pass

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True


def test_reseal_verification_files_dry_run_and_apply(
    tmp_path: Path, monkeypatch
) -> None:
    new_key = "new_verification_key_at_least_32_characters_01"
    old_red_key = "legacy_redaction_key_for_verification_32chars"
    old_jwt_key = "legacy_jwt_secret_used_for_verification_32chars"

    monkeypatch.setenv("VERIFICATION_ENCRYPTION_KEY", new_key)
    monkeypatch.setenv("REDACTION_ENCRYPTION_KEY", old_red_key)
    monkeypatch.setenv("JWT_SECRET_KEY", old_jwt_key)
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        pid1 = uuid.uuid4()
        pid2 = uuid.uuid4()
        (tmp_path / str(pid1)).mkdir()
        (tmp_path / str(pid2)).mkdir()
        (tmp_path / "not-a-uuid").mkdir()

        payload1 = b"\xff\xd8\xff\xe0legacy-id-front"
        payload2 = b"\x89PNG\r\n\x1a\nlegacy-selfie"
        payload3 = b"%PDF-1.4already-agcm"

        f1 = tmp_path / str(pid1) / "id_card.enc"
        f2 = tmp_path / str(pid2) / "selfie.enc"
        f3 = tmp_path / str(pid2) / "bar_card.enc"
        unknown_file = tmp_path / str(pid1) / "notes.txt"
        non_uuid_file = tmp_path / "not-a-uuid" / "id_card.enc"

        f1.write_bytes(_make_legacy_twkdoc1(payload1, old_red_key))
        f2.write_bytes(_make_legacy_twkdoc1(payload2, old_jwt_key))
        f3.write_bytes(seal_bytes(payload3))
        unknown_file.write_bytes(b"untouched")
        non_uuid_file.write_bytes(b"untouched")

        dry_counts = reseal_verification_files(tmp_path, dry_run=True)
        assert dry_counts == {"files_already_current": 1, "files_resealed": 2}
        with pytest.raises(VerificationStorageError):
            open_bytes(f1.read_bytes())

        apply_counts = reseal_verification_files(tmp_path, dry_run=False)
        assert apply_counts == {"files_already_current": 1, "files_resealed": 2}

        assert f1.read_bytes().startswith(b"TWKAGCM1:")
        assert f2.read_bytes().startswith(b"TWKAGCM1:")
        assert open_bytes(f1.read_bytes()) == payload1
        assert open_bytes(f2.read_bytes()) == payload2
        assert open_bytes(f3.read_bytes()) == payload3
        assert unknown_file.read_bytes() == b"untouched"
        assert non_uuid_file.read_bytes() == b"untouched"
        assert not (tmp_path / str(pid1) / "id_card.tmp").exists()

        second_run = reseal_verification_files(tmp_path, dry_run=False)
        assert second_run == {"files_already_current": 3, "files_resealed": 0}
    finally:
        get_settings.cache_clear()


def test_reseal_redaction_placeholders_dry_run_apply_and_dedup(monkeypatch) -> None:
    enc_key = "legacy_redaction_enc_key_at_least_32_chars"
    hmac_key = "new_hmac_key_at_least_32_characters_long"
    jwt_key = "legacy_jwt_secret_key_at_least_32_chars_00"

    monkeypatch.setenv("REDACTION_ENCRYPTION_KEY", enc_key)
    monkeypatch.setenv("REDACTION_HMAC_KEY", hmac_key)
    monkeypatch.setenv("JWT_SECRET_KEY", jwt_key)
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        scope_id = uuid.uuid4()
        now = datetime.now(UTC)
        r_v1_enc = RedactionPlaceholder(
            id=uuid.uuid4(),
            scope_type="conversation",
            scope_id=scope_id,
            entity_type=EntityType.PHONE.value,
            placeholder="[هاتف_1]",
            original_value=_make_legacy_v1("01012345678", enc_key),
            lookup_key=hashlib.sha256(b"01012345678").hexdigest(),
            created_at=now,
        )
        r_v1_dup = RedactionPlaceholder(
            id=uuid.uuid4(),
            scope_type="conversation",
            scope_id=scope_id,
            entity_type=EntityType.PHONE.value,
            placeholder="[هاتف_2]",
            original_value=_make_legacy_v1("٠١٠١٢٣٤٥٦٧٨", jwt_key),
            lookup_key=hashlib.sha256(b"legacy-dup").hexdigest(),
            created_at=now + timedelta(seconds=1),
        )
        r_stale_lookup = RedactionPlaceholder(
            id=uuid.uuid4(),
            scope_type="conversation",
            scope_id=scope_id,
            entity_type=EntityType.PERSON.value,
            placeholder="[شخص_1]",
            original_value=seal_value("أحمد محمود"),
            lookup_key=hashlib.sha256("أحمد محمود".encode("utf-8")).hexdigest(),
            created_at=now,
        )
        r_current = RedactionPlaceholder(
            id=uuid.uuid4(),
            scope_type="conversation",
            scope_id=scope_id,
            entity_type=EntityType.EMAIL.value,
            placeholder="[بريد_1]",
            original_value=seal_value("client@example.com"),
            lookup_key=hmac_lookup_key(
                EntityType.EMAIL.value,
                normalize(EntityType.EMAIL, "client@example.com"),
            ),
            created_at=now,
        )

        db = _FakePlaceholderSession([r_v1_enc, r_v1_dup, r_stale_lookup, r_current])

        dry_counts = reseal_redaction_placeholders(db, dry_run=True)  # type: ignore[arg-type]
        assert dry_counts == {
            "duplicates_merged": 1,
            "lookup_keys_updated": 1,
            "placeholders_already_current": 1,
            "placeholders_resealed": 1,
        }
        assert db.rolled_back is True
        assert db.committed is False
        with pytest.raises(RedactionCryptoError):
            open_value(r_v1_enc.original_value)

        apply_counts = reseal_redaction_placeholders(db, dry_run=False)  # type: ignore[arg-type]
        assert apply_counts == {
            "duplicates_merged": 1,
            "lookup_keys_updated": 1,
            "placeholders_already_current": 1,
            "placeholders_resealed": 1,
        }
        assert db.committed is True
        assert len(db.rows) == 3
        assert open_value(r_v1_enc.original_value) == "01012345678"
        assert r_v1_enc.lookup_key == hmac_lookup_key(
            EntityType.PHONE.value, "01012345678"
        )
        assert r_stale_lookup.lookup_key == hmac_lookup_key(
            EntityType.PERSON.value, normalize(EntityType.PERSON, "أحمد محمود")
        )

        second_counts = reseal_redaction_placeholders(db, dry_run=False)  # type: ignore[arg-type]
        assert second_counts == {
            "duplicates_merged": 0,
            "lookup_keys_updated": 0,
            "placeholders_already_current": 3,
            "placeholders_resealed": 0,
        }
    finally:
        get_settings.cache_clear()


def test_reseal_cli_prints_counts_only_without_pii(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    enc_key = "legacy_redaction_enc_key_at_least_32_chars"
    hmac_key = "new_hmac_key_at_least_32_characters_long"
    ver_key = "new_verification_key_at_least_32_characters_01"
    monkeypatch.setenv("REDACTION_ENCRYPTION_KEY", enc_key)
    monkeypatch.setenv("REDACTION_HMAC_KEY", hmac_key)
    monkeypatch.setenv("VERIFICATION_ENCRYPTION_KEY", ver_key)

    pid = uuid.uuid4()
    (tmp_path / str(pid)).mkdir()
    (tmp_path / str(pid) / "id_front.enc").write_bytes(
        _make_legacy_twkdoc1(b"\xff\xd8\xff\xe001099887766", enc_key)
    )
    fake_db = _FakePlaceholderSession(
        [
            RedactionPlaceholder(
                id=uuid.uuid4(),
                scope_type="conversation",
                scope_id=uuid.uuid4(),
                entity_type=EntityType.PHONE.value,
                placeholder="[هاتف_1]",
                original_value=_make_legacy_v1("01099887766", enc_key),
                lookup_key="0" * 64,
                created_at=datetime.now(UTC),
            )
        ]
    )

    class _SessionCtx:
        def __init__(self, _engine) -> None:
            pass

        def __enter__(self) -> _FakePlaceholderSession:
            return fake_db

        def __exit__(self, *_args) -> bool:
            return False

    fake_settings = SimpleNamespace(verification_storage_dir=str(tmp_path))
    with (
        patch("scripts.reseal_legacy_crypto.get_settings", return_value=fake_settings),
        patch("scripts.reseal_legacy_crypto.get_engine", return_value=object()),
        patch("scripts.reseal_legacy_crypto.Session", _SessionCtx),
    ):
        rc = reseal_main(["--dry-run"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "01099887766" not in out
    assert str(pid) not in out
    parsed = json.loads(out)
    assert parsed == {
        "dry_run": True,
        "duplicates_merged": 0,
        "files_already_current": 0,
        "files_resealed": 1,
        "lookup_keys_updated": 0,
        "placeholders_already_current": 0,
        "placeholders_resealed": 1,
    }


def test_reseal_verification_files_warns_when_storage_dir_missing(
    tmp_path: Path, capsys
) -> None:
    missing_dir = tmp_path / "does-not-exist"
    counts = reseal_verification_files(missing_dir, dry_run=True)

    assert counts == {
        "files_already_current": 0,
        "files_resealed": 0,
    }
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "WARNING" in captured.err
    assert "VERIFICATION_STORAGE_DIR" in captured.err
    assert str(missing_dir) not in captured.err

    class _EmptySessionCtx:
        def __init__(self, _engine) -> None:
            pass

        def __enter__(self) -> _FakePlaceholderSession:
            return _FakePlaceholderSession([])

        def __exit__(self, *_args) -> bool:
            return False

    fake_settings = SimpleNamespace(verification_storage_dir=str(missing_dir))
    with (
        patch("scripts.reseal_legacy_crypto.get_settings", return_value=fake_settings),
        patch("scripts.reseal_legacy_crypto.get_engine", return_value=object()),
        patch("scripts.reseal_legacy_crypto.Session", _EmptySessionCtx),
    ):
        rc = reseal_main(["--dry-run"])

    assert rc == 0
    cli_captured = capsys.readouterr()
    assert "WARNING" in cli_captured.err
    assert "VERIFICATION_STORAGE_DIR" in cli_captured.err
    assert str(missing_dir) not in cli_captured.err
    assert json.loads(cli_captured.out) == {
        "dry_run": True,
        "duplicates_merged": 0,
        "files_already_current": 0,
        "files_resealed": 0,
        "lookup_keys_updated": 0,
        "placeholders_already_current": 0,
        "placeholders_resealed": 0,
    }


@pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL not set; skipping PostgreSQL re-seal integration test.",
)
def test_reseal_redaction_placeholders_postgres_integration(monkeypatch) -> None:
    from sqlalchemy import create_engine, delete
    from sqlalchemy.orm import Session

    enc_key = os.environ["REDACTION_ENCRYPTION_KEY"]
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url, pool_pre_ping=True)
    scope_id = uuid.uuid4()
    try:
        with Session(engine) as db:
            row = RedactionPlaceholder(
                id=uuid.uuid4(),
                scope_type="conversation",
                scope_id=scope_id,
                entity_type=EntityType.PHONE.value,
                placeholder="[هاتف_1]",
                original_value=_make_legacy_v1("01055554444", enc_key),
                lookup_key=hashlib.sha256(b"01055554444").hexdigest(),
            )
            db.add(row)
            db.commit()

            counts = reseal_redaction_placeholders(db, dry_run=False)
            assert counts["placeholders_resealed"] >= 1
            db.refresh(row)
            assert open_value(row.original_value) == "01055554444"
            assert row.lookup_key == hmac_lookup_key(
                EntityType.PHONE.value, "01055554444"
            )
    finally:
        with Session(engine) as db:
            db.execute(
                delete(RedactionPlaceholder).where(
                    RedactionPlaceholder.scope_id == scope_id
                )
            )
            db.commit()
        engine.dispose()
