"""Encrypted verification document storage & purge (SCRUM-497, 547, 556)."""

from __future__ import annotations

import hashlib
import hmac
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

VerificationDocKind = Literal["bar_card", "id_front", "id_back", "selfie"]
DOC_KINDS: tuple[VerificationDocKind, ...] = (
    "bar_card",
    "id_front",
    "id_back",
    "selfie",
)
# Files saved before SCRUM-548 as "id_card" are read as the ID's front.
_LEGACY_NAMES = {"id_front": "id_card"}
_KNOWN_FILES = frozenset(f"{n}.enc" for n in (*DOC_KINDS, *_LEGACY_NAMES.values()))
# What a write leaves while it runs (``save``: write then rename).
_PARTIAL_FILES = frozenset(f"{n}.tmp" for n in (*DOC_KINDS, *_LEGACY_NAMES.values()))
# Every file name the store itself writes. The purge job deletes nothing else.
_OWN_FILES = _KNOWN_FILES | _PARTIAL_FILES


def _is_profile_folder(path: Path) -> bool:
    try:
        uuid.UUID(path.name)
    except ValueError:
        return False
    return path.is_dir() and not path.is_symlink()


VERIFICATION_DOC_TYPES = ("verification_id", "verification_selfie")
# Older Document rows name a file by type; nothing writes these rows any more.
DOC_TYPE_KINDS: dict[str, VerificationDocKind] = {
    "verification_id": "id_front",
    "verification_selfie": "selfie",
}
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

# Read-only legacy format; remove after re-seal job (SCRUM-616, target 2027-01-15).
_LEGACY_MAGIC = b"TWKDOC1:"
_LEGACY_NONCE_LEN = 16
_LEGACY_MAC_LEN = 32
_LEGACY_DOMAIN = b"tawkeel:verification:docs:v1"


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


def _legacy_keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    blocks: list[bytes] = []
    counter = 0
    produced = 0
    while produced < length:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(8, "big")).digest()
        blocks.append(block)
        produced += len(block)
        counter += 1
    return b"".join(blocks)[:length]


def _legacy_secret_candidates(secret: str | None) -> list[str]:
    if secret is not None:
        cleaned = secret.strip()
        if len(cleaned) < 16:
            raise VerificationStorageError(
                "Encryption secret must be at least 16 chars"
            )
        return [cleaned]

    raws: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        cleaned = candidate.strip()
        if len(cleaned) >= 16 and cleaned not in seen:
            seen.add(cleaned)
            raws.append(cleaned)

    for env_var in (
        "VERIFICATION_ENCRYPTION_KEY",
        "REDACTION_ENCRYPTION_KEY",
        "JWT_SECRET_KEY",
    ):
        _add(os.environ.get(env_var, ""))
    try:
        settings = get_settings()
        for attr in (
            "verification_encryption_key",
            "redaction_encryption_key",
            "jwt_secret_key",
        ):
            val = getattr(settings, attr, None)
            if val is not None and hasattr(val, "get_secret_value"):
                _add(val.get_secret_value())
    except Exception:
        pass
    return raws


def _open_legacy_twkdoc1(blob: bytes, *, secret: str | None = None) -> bytes:
    min_len = len(_LEGACY_MAGIC) + _LEGACY_NONCE_LEN + _LEGACY_MAC_LEN
    if len(blob) < min_len:
        raise VerificationStorageError("Invalid encrypted verification document")
    offset = len(_LEGACY_MAGIC)
    mac_end = offset + _LEGACY_NONCE_LEN + _LEGACY_MAC_LEN
    nonce = blob[offset : offset + _LEGACY_NONCE_LEN]
    mac = blob[offset + _LEGACY_NONCE_LEN : mac_end]
    ciphertext = blob[mac_end:]

    for raw in _legacy_secret_candidates(secret):
        master = hmac.new(raw.encode("utf-8"), _LEGACY_DOMAIN, hashlib.sha256).digest()
        enc_key = hmac.new(master, b"enc:" + nonce, hashlib.sha256).digest()
        mac_key = hmac.new(master, b"mac:" + nonce, hashlib.sha256).digest()
        expected = hmac.new(
            mac_key, _LEGACY_MAGIC + nonce + ciphertext, hashlib.sha256
        ).digest()
        if hmac.compare_digest(mac, expected):
            stream = _legacy_keystream(enc_key, nonce, len(ciphertext))
            return bytes(a ^ b for a, b in zip(ciphertext, stream))

    raise VerificationStorageError("Verification document authentication failed")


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

    if blob.startswith(_LEGACY_MAGIC):
        return _open_legacy_twkdoc1(blob, secret=secret)

    raise VerificationStorageError("Invalid encrypted verification document")


class EncryptedVerificationStore:
    """Stores lawyer verification images encrypted at rest outside web roots."""

    def __init__(self, root: Path | str | None = None, *, secret: str | None = None):
        if root is None:
            root = Path(get_settings().verification_storage_dir)
        self._root = Path(root)
        self._secret = secret

    def _file(self, profile_id: uuid.UUID, name: str) -> Path:
        return self._root / str(profile_id) / f"{name}.enc"

    def _path_for(self, profile_id: uuid.UUID, kind: VerificationDocKind) -> Path:
        if kind not in DOC_KINDS:
            raise ValueError(f"Unsupported verification doc kind: {kind!r}")
        path = self._file(profile_id, kind)
        legacy = _LEGACY_NAMES.get(kind)
        if legacy and not path.is_file() and self._file(profile_id, legacy).is_file():
            return self._file(profile_id, legacy)
        return path

    def save(
        self, profile_id: uuid.UUID, kind: VerificationDocKind, data: bytes
    ) -> Path:
        """Validate, encrypt and store; replaces an earlier file of this kind."""
        validate_verification_document(data)
        if kind not in DOC_KINDS:
            raise ValueError(f"Unsupported verification doc kind: {kind!r}")
        path = self._file(profile_id, kind)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write then rename, so a failed write never leaves half a file behind.
        partial = path.with_suffix(".tmp")
        partial.write_bytes(seal_bytes(data, secret=self._secret))
        os.replace(partial, path)
        if legacy := _LEGACY_NAMES.get(kind):
            _shred(self._file(profile_id, legacy))
        return path

    def load(self, profile_id: uuid.UUID, kind: VerificationDocKind) -> bytes:
        path = self._path_for(profile_id, kind)
        if not path.is_file():
            raise FileNotFoundError(f"Verification document not found: {kind}")
        return open_bytes(path.read_bytes(), secret=self._secret)

    def exists(self, profile_id: uuid.UUID, kind: VerificationDocKind) -> bool:
        return self._path_for(profile_id, kind).is_file()

    def present(self, profile_id: uuid.UUID) -> dict[str, bool]:
        """Which kinds are on file, without reading them."""
        return {kind: self.exists(profile_id, kind) for kind in DOC_KINDS}

    # --- for the purge job (SCRUM-556) ---

    def entries(self) -> list[str]:
        """The profile folders in the store root (UUID-named folders). Anything
        else there isn't the store's and is never touched (``unknown``)."""
        if not self._root.is_dir():
            return []
        return sorted(p.name for p in self._root.iterdir() if _is_profile_folder(p))

    def unknown(self) -> int:
        """Entries the store didn't write: anything in the root that isn't a
        profile folder, and anything in a profile folder that isn't one of the
        store's file names. The purge job skips them and logs this count."""
        if not self._root.is_dir():
            return 0
        count = 0
        for entry in self._root.iterdir():
            if not _is_profile_folder(entry):
                count += 1
                continue
            count += sum(
                1 for f in entry.iterdir() if not (f.is_file() and f.name in _OWN_FILES)
            )
        return count

    def _own(self, name: str, partial_only: bool) -> list[Path]:
        entry = self._root / name
        if not _is_profile_folder(entry):
            return []
        wanted = _PARTIAL_FILES if partial_only else _OWN_FILES
        return [
            f
            for f in entry.iterdir()
            if f.is_file() and not f.is_symlink() and f.name in wanted
        ]

    def count(self, name: str, *, partial_only: bool = False) -> int:
        """The store's own files in one profile folder; ``partial_only``: only
        half-written ones (a failed write)."""
        return len(self._own(name, partial_only))

    def purge_entry(self, name: str, *, partial_only: bool = False) -> int:
        """Overwrite and remove the store's own files in one profile folder
        (``partial_only``: keep the documents); the folder goes once empty.
        Unknown files stay where they are."""
        removed = sum(_shred(f) for f in self._own(name, partial_only))
        entry = self._root / name
        if _is_profile_folder(entry) and not any(entry.iterdir()):
            entry.rmdir()
        return removed

    def purge_profile(self, profile_id: uuid.UUID) -> int:
        """Overwrite and unlink every verification image for ``profile_id``."""
        names = (*DOC_KINDS, *_LEGACY_NAMES.values())
        removed = sum(_shred(self._file(profile_id, name)) for name in names)
        profile_dir = self._root / str(profile_id)
        if profile_dir.is_dir() and not any(profile_dir.iterdir()):
            profile_dir.rmdir()
        return removed


def _shred(path: Path) -> bool:
    """Overwrite then remove ``path``; False if it wasn't there."""
    if not path.is_file():
        return False
    size = path.stat().st_size
    if size > 0:
        path.write_bytes(b"\x00" * size)
    path.unlink()
    return True


def delete_verification_document_rows(db: Session, user_id: uuid.UUID) -> int:
    """Delete the user's verification Document rows in the caller's
    transaction. The files go after the commit (``purge_profile``), so a
    rollback deletes nothing (SCRUM-556)."""
    result = db.execute(
        delete(Document).where(
            Document.owner_id == user_id,
            Document.type.in_(VERIFICATION_DOC_TYPES),
        )
    )
    db.flush()
    return result.rowcount
