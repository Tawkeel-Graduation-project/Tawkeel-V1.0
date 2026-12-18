"""Encrypted verification document storage & purge (SCRUM-497, 547, 556)."""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any, Literal

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import Document
from services.security.documents import DocumentSecurityError, scan_bytes_for_malware

VerificationDocKind = Literal["id_card", "selfie"]
VERIFICATION_DOC_TYPES = ("verification_id", "verification_selfie")
MAX_VERIFICATION_DOC_BYTES = 5 * 1024 * 1024  # 5 MiB

_MAGIC = b"TWKAGCM1:"
_NONCE_LEN = 12
_TAG_LEN = 16
_AAD = b"tawkeel:verification:doc:v1"
_HKDF_INFO = b"tawkeel:verification:aes256gcm:v1"
_ALLOWED_DOC_PREFIXES: tuple[bytes, ...] = (
    b"\xff\xd8\xff",  # JPEG
    b"\x89PNG\r\n\x1a\n",  # PNG
    b"%PDF-",  # PDF
)


class VerificationStorageError(RuntimeError):
    """Raised when encrypted verification storage or validation fails."""


def _derive_aes_key(secret: str | None = None) -> bytes:
    if secret is not None:
        raw = secret.strip()
    else:
        raw = os.environ.get("VERIFICATION_ENCRYPTION_KEY", "").strip()
        if not raw:
            val = getattr(get_settings(), "verification_encryption_key", None)
            if val is not None and hasattr(val, "get_secret_value"):
                raw = val.get_secret_value().strip()
    if len(raw) < 32 or raw.startswith("replace_with"):
        raise VerificationStorageError(
            "VERIFICATION_ENCRYPTION_KEY must be configured with at least 32 characters"
        )
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=_HKDF_INFO,
    ).derive(raw.encode("utf-8"))


def require_verification_key(settings: Any) -> None:
    """Validate that VERIFICATION_ENCRYPTION_KEY is set and valid at startup."""
    raw = ""
    val = getattr(settings, "verification_encryption_key", None)
    if val is not None and hasattr(val, "get_secret_value"):
        raw = val.get_secret_value().strip()
    if not raw:
        raw = os.environ.get("VERIFICATION_ENCRYPTION_KEY", "").strip()
    if len(raw) < 32 or raw.startswith("replace_with"):
        raise VerificationStorageError(
            "VERIFICATION_ENCRYPTION_KEY must be configured with at least 32 characters"
        )


def validate_verification_document(data: bytes) -> None:
    """Validate size, JPEG/PNG/PDF magic bytes, and malware scan on upload."""
    if not data:
        raise VerificationStorageError("Verification document is empty")
    if len(data) > MAX_VERIFICATION_DOC_BYTES:
        raise VerificationStorageError("Verification document exceeds 5 MiB limit")
    if not any(data.startswith(prefix) for prefix in _ALLOWED_DOC_PREFIXES):
        raise VerificationStorageError("Unsupported verification document signature")
    try:
        scan_bytes_for_malware(data)
    except DocumentSecurityError as exc:
        raise VerificationStorageError(str(exc)) from exc


def seal_bytes(data: bytes, *, secret: str | None = None) -> bytes:
    """Encrypt and authenticate verification bytes using AES-256-GCM."""
    aes_key = _derive_aes_key(secret)
    nonce = os.urandom(_NONCE_LEN)
    ciphertext = AESGCM(aes_key).encrypt(nonce, data, _AAD)
    return _MAGIC + nonce + ciphertext


def open_bytes(blob: bytes, *, secret: str | None = None) -> bytes:
    """Verify authenticity and decrypt verification bytes."""
    if blob.startswith(_MAGIC):
        min_len = len(_MAGIC) + _NONCE_LEN + _TAG_LEN
        if len(blob) < min_len:
            raise VerificationStorageError("Invalid encrypted verification document")
        offset = len(_MAGIC)
        nonce = blob[offset : offset + _NONCE_LEN]
        ciphertext = blob[offset + _NONCE_LEN :]
        aes_key = _derive_aes_key(secret)
        try:
            return AESGCM(aes_key).decrypt(nonce, ciphertext, _AAD)
        except (InvalidTag, ValueError) as exc:
            raise VerificationStorageError(
                "Verification document authentication failed"
            ) from exc

    raise VerificationStorageError("Invalid encrypted verification document")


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
        validate_verification_document(data)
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
