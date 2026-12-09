"""Encrypted verification document storage & purge (SCRUM-497, 547, 556)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from pathlib import Path
from typing import Literal

from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import Document

VerificationDocKind = Literal["id_card", "selfie"]
VERIFICATION_DOC_TYPES = ("verification_id", "verification_selfie")

_MAGIC = b"TWKDOC1:"
_NONCE_LEN = 16
_MAC_LEN = 32


class VerificationStorageError(RuntimeError):
    """Raised when encrypted verification storage fails."""


def _derive_master_key(secret: str | None = None) -> bytes:
    raw = (secret or "").strip()
    if not raw:
        settings = get_settings()
        enc_key = getattr(settings, "redaction_encryption_key", None)
        if enc_key is not None:
            raw = enc_key.get_secret_value().strip()
        else:
            raw = settings.jwt_secret_key.get_secret_value().strip()
    if len(raw) < 16:
        raise VerificationStorageError("Encryption secret must be at least 16 chars")
    return hmac.new(
        raw.encode("utf-8"), b"tawkeel:verification:docs:v1", hashlib.sha256
    ).digest()


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    blocks: list[bytes] = []
    counter = 0
    produced = 0
    while produced < length:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(8, "big")).digest()
        blocks.append(block)
        produced += len(block)
        counter += 1
    return b"".join(blocks)[:length]


def seal_bytes(data: bytes, *, secret: str | None = None) -> bytes:
    master = _derive_master_key(secret)
    nonce = secrets.token_bytes(_NONCE_LEN)
    enc_key = hmac.new(master, b"enc:" + nonce, hashlib.sha256).digest()
    mac_key = hmac.new(master, b"mac:" + nonce, hashlib.sha256).digest()
    stream = _keystream(enc_key, nonce, len(data))
    ciphertext = bytes(a ^ b for a, b in zip(data, stream))
    mac = hmac.new(mac_key, _MAGIC + nonce + ciphertext, hashlib.sha256).digest()
    return _MAGIC + nonce + mac + ciphertext


def open_bytes(blob: bytes, *, secret: str | None = None) -> bytes:
    min_len = len(_MAGIC) + _NONCE_LEN + _MAC_LEN
    if len(blob) < min_len or not blob.startswith(_MAGIC):
        raise VerificationStorageError("Invalid encrypted verification document")
    offset = len(_MAGIC)
    nonce = blob[offset : offset + _NONCE_LEN]
    mac = blob[offset + _NONCE_LEN : offset + _NONCE_LEN + _MAC_LEN]
    ciphertext = blob[offset + _NONCE_LEN + _MAC_LEN :]

    master = _derive_master_key(secret)
    enc_key = hmac.new(master, b"enc:" + nonce, hashlib.sha256).digest()
    mac_key = hmac.new(master, b"mac:" + nonce, hashlib.sha256).digest()
    expected = hmac.new(mac_key, _MAGIC + nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expected):
        raise VerificationStorageError("Verification document authentication failed")
    stream = _keystream(enc_key, nonce, len(ciphertext))
    return bytes(a ^ b for a, b in zip(ciphertext, stream))


class EncryptedVerificationStore:
    """Stores lawyer ID & selfie images encrypted at rest outside web roots."""

    def __init__(self, root: Path | str | None = None, *, secret: str | None = None):
        if root is None:
            root = Path(get_settings().verification_storage_dir)
        self._root = Path(root)
        self._secret = secret

    def _path_for(self, profile_id: uuid.UUID, kind: VerificationDocKind) -> Path:
        if kind not in ("id_card", "selfie"):
            raise ValueError(f"Unsupported verification doc kind: {kind!r}")
        return self._root / str(profile_id) / f"{kind}.enc"

    def save(
        self, profile_id: uuid.UUID, kind: VerificationDocKind, data: bytes
    ) -> Path:
        path = self._path_for(profile_id, kind)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(seal_bytes(data, secret=self._secret))
        return path

    def load(self, profile_id: uuid.UUID, kind: VerificationDocKind) -> bytes:
        path = self._path_for(profile_id, kind)
        if not path.is_file():
            raise FileNotFoundError(f"Verification document not found: {kind}")
        return open_bytes(path.read_bytes(), secret=self._secret)

    def exists(self, profile_id: uuid.UUID, kind: VerificationDocKind) -> bool:
        return self._path_for(profile_id, kind).is_file()

    def purge_profile(self, profile_id: uuid.UUID) -> int:
        """Overwrite and unlink ID & selfie images for ``profile_id``."""
        removed = 0
        for kind in ("id_card", "selfie"):
            path = self._path_for(profile_id, kind)
            if path.is_file():
                size = path.stat().st_size
                if size > 0:
                    path.write_bytes(b"\x00" * size)
                path.unlink()
                removed += 1
        profile_dir = self._root / str(profile_id)
        if profile_dir.is_dir() and not any(profile_dir.iterdir()):
            profile_dir.rmdir()
        return removed


def purge_lawyer_verification_images(
    db: Session,
    *,
    profile_id: uuid.UUID,
    user_id: uuid.UUID,
    store: EncryptedVerificationStore | None = None,
) -> int:
    """Delete encrypted ID/selfie files and their Document rows after decision."""
    active_store = store or EncryptedVerificationStore()
    files_removed = active_store.purge_profile(profile_id)
    db.execute(
        delete(Document).where(
            Document.owner_id == user_id,
            Document.type.in_(VERIFICATION_DOC_TYPES),
        )
    )
    db.flush()
    return files_removed
