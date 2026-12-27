"""One-off migration to re-seal legacy v1:/TWKDOC1: secrets (SCRUM-616).

Re-encrypts any remaining ``v1:`` ``redaction_placeholders`` rows to ``agcm1:``
+ HKDF ``hmac_lookup_key`` and any ``TWKDOC1:`` verification files to
``TWKAGCM1:``. Prints aggregate counts only (never plaintext PII, IDs, or keys).

Usage (from backend/):
    uv run python -m scripts.reseal_legacy_crypto --dry-run
    uv run python -m scripts.reseal_legacy_crypto
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import uuid
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
for _path in (REPO_ROOT, BACKEND_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from services.llm.redaction.crypto import (  # noqa: E402
    RedactionCryptoError,
    hmac_lookup_key,
    open_value,
    seal_value,
)
from services.llm.redaction.labels import EntityType  # noqa: E402
from services.llm.redaction.normalize import normalize  # noqa: E402
from services.security.verification_storage import (  # noqa: E402
    VerificationStorageError,
    seal_bytes,
)
from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.db.models import RedactionPlaceholder  # noqa: E402
from app.db.session import get_engine  # noqa: E402

_V1_PREFIX = b"v1:"
_AGCM1_PREFIX = b"agcm1:"
_TWKDOC1_MAGIC = b"TWKDOC1:"
_TWKAGCM1_MAGIC = b"TWKAGCM1:"

_LEGACY_NONCE_LEN = 16
_LEGACY_MAC_LEN = 32
_LEGACY_REDACTION_DOMAIN = b"tawkeel:redaction:enc:v1"
_LEGACY_VERIFICATION_DOMAIN = b"tawkeel:verification:docs:v1"

_KNOWN_VERIFICATION_FILES = frozenset(
    f"{name}.enc" for name in ("bar_card", "id_front", "id_back", "selfie", "id_card")
)


def _is_uuid_dir(path: Path) -> bool:
    try:
        uuid.UUID(path.name)
    except ValueError:
        return False
    return path.is_dir() and not path.is_symlink()


def _resolve_legacy_secrets(
    explicit: Sequence[str] | None,
    *,
    env_vars: tuple[str, ...],
    settings_attrs: tuple[str, ...],
) -> list[str]:
    if explicit is not None:
        cleaned = [s.strip() for s in explicit if len(s.strip()) >= 16]
        if not cleaned:
            raise ValueError("At least one legacy secret (>= 16 chars) is required")
        return cleaned

    raws: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        cleaned = candidate.strip()
        if len(cleaned) >= 16 and cleaned not in seen:
            seen.add(cleaned)
            raws.append(cleaned)

    for env_var in env_vars:
        _add(os.environ.get(env_var, ""))

    try:
        settings = get_settings()
        for attr in settings_attrs:
            val = getattr(settings, attr, None)
            if val is not None and hasattr(val, "get_secret_value"):
                _add(val.get_secret_value())
    except Exception:
        pass
    return raws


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


def _open_legacy_ctr(
    blob: bytes,
    *,
    prefix: bytes,
    masters: Sequence[bytes],
    error_cls: type[Exception],
    error_message: str,
) -> bytes:
    min_len = len(prefix) + _LEGACY_NONCE_LEN + _LEGACY_MAC_LEN
    if not blob.startswith(prefix) or len(blob) < min_len:
        raise error_cls(error_message)

    offset = len(prefix)
    mac_end = offset + _LEGACY_NONCE_LEN + _LEGACY_MAC_LEN
    nonce = blob[offset : offset + _LEGACY_NONCE_LEN]
    mac = blob[offset + _LEGACY_NONCE_LEN : mac_end]
    ciphertext = blob[mac_end:]

    for master in masters:
        enc_key = hmac.new(master, b"enc:" + nonce, hashlib.sha256).digest()
        mac_key = hmac.new(master, b"mac:" + nonce, hashlib.sha256).digest()
        expected = hmac.new(
            mac_key, prefix + nonce + ciphertext, hashlib.sha256
        ).digest()
        if hmac.compare_digest(mac, expected):
            stream = _legacy_keystream(enc_key, nonce, len(ciphertext))
            return bytes(a ^ b for a, b in zip(ciphertext, stream))

    raise error_cls(error_message)


def _decrypt_legacy_v1(raw: bytes, candidate_secrets: Sequence[str]) -> str:
    masters = [
        hmac.new(
            secret.encode("utf-8"), _LEGACY_REDACTION_DOMAIN, hashlib.sha256
        ).digest()
        for secret in candidate_secrets
    ]
    masters.extend(
        hashlib.sha256(secret.encode("utf-8")).digest() for secret in candidate_secrets
    )
    plaintext = _open_legacy_ctr(
        raw,
        prefix=_V1_PREFIX,
        masters=masters,
        error_cls=RedactionCryptoError,
        error_message="Legacy v1 sealed value authentication failed",
    )
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RedactionCryptoError("Corrupted legacy sealed value payload") from exc


def _decrypt_legacy_twkdoc1(blob: bytes, candidate_secrets: Sequence[str]) -> bytes:
    masters = [
        hmac.new(
            secret.encode("utf-8"), _LEGACY_VERIFICATION_DOMAIN, hashlib.sha256
        ).digest()
        for secret in candidate_secrets
    ]
    return _open_legacy_ctr(
        blob,
        prefix=_TWKDOC1_MAGIC,
        masters=masters,
        error_cls=VerificationStorageError,
        error_message="Legacy TWKDOC1 verification document authentication failed",
    )


def reseal_redaction_placeholders(
    db: Session,
    *,
    legacy_secrets: Sequence[str] | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    """Re-seal ``v1:`` ``redaction_placeholders`` rows and HMAC lookup keys."""
    secrets = _resolve_legacy_secrets(
        legacy_secrets,
        env_vars=("REDACTION_ENCRYPTION_KEY", "JWT_SECRET_KEY"),
        settings_attrs=("redaction_encryption_key", "jwt_secret_key"),
    )
    counts: Counter[str] = Counter(
        {
            "placeholders_resealed": 0,
            "lookup_keys_updated": 0,
            "duplicates_merged": 0,
            "placeholders_already_current": 0,
        }
    )

    rows = list(
        db.scalars(
            select(RedactionPlaceholder).order_by(
                RedactionPlaceholder.created_at, RedactionPlaceholder.id
            )
        ).all()
    )
    seen_keys: set[tuple[str, Any, str, str]] = set()

    for row in rows:
        try:
            raw = base64.urlsafe_b64decode(row.original_value.encode("ascii"))
        except Exception as exc:
            raise RedactionCryptoError("Malformed sealed placeholder value") from exc

        is_legacy = raw.startswith(_V1_PREFIX)
        if is_legacy:
            plaintext = _decrypt_legacy_v1(raw, secrets)
            new_sealed = seal_value(plaintext)
        elif raw.startswith(_AGCM1_PREFIX):
            plaintext = open_value(row.original_value)
            new_sealed = row.original_value
        else:
            raise RedactionCryptoError("Unsupported sealed placeholder envelope")

        entity_type = EntityType(row.entity_type)
        expected_lookup = hmac_lookup_key(
            entity_type.value, normalize(entity_type, plaintext)
        )
        key_tuple = (row.scope_type, row.scope_id, row.entity_type, expected_lookup)

        if not is_legacy and row.lookup_key == expected_lookup:
            seen_keys.add(key_tuple)
            counts["placeholders_already_current"] += 1
            continue

        duplicate = key_tuple in seen_keys
        if not duplicate and row.lookup_key != expected_lookup:
            existing = db.scalar(
                select(RedactionPlaceholder).where(
                    RedactionPlaceholder.scope_type == row.scope_type,
                    RedactionPlaceholder.scope_id == row.scope_id,
                    RedactionPlaceholder.entity_type == row.entity_type,
                    RedactionPlaceholder.lookup_key == expected_lookup,
                    RedactionPlaceholder.id != row.id,
                )
            )
            duplicate = existing is not None

        if duplicate:
            counts["duplicates_merged"] += 1
            if not dry_run:
                db.delete(row)
                db.flush()
            continue

        seen_keys.add(key_tuple)
        if is_legacy:
            counts["placeholders_resealed"] += 1
        elif row.lookup_key != expected_lookup:
            counts["lookup_keys_updated"] += 1

        if not dry_run:
            row.original_value = new_sealed
            row.lookup_key = expected_lookup
            db.flush()

    if dry_run:
        db.rollback()
    else:
        db.commit()

    return dict(sorted(counts.items()))


def reseal_verification_files(
    storage_dir: Path,
    *,
    legacy_secrets: Sequence[str] | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    """Re-seal ``TWKDOC1:`` verification files to ``TWKAGCM1:`` in place."""
    counts: Counter[str] = Counter(
        {
            "files_resealed": 0,
            "files_already_current": 0,
        }
    )
    if not storage_dir.is_dir():
        print(
            "WARNING: verification storage directory does not exist; "
            "0 verification files checked (check VERIFICATION_STORAGE_DIR).",
            file=sys.stderr,
        )
        return dict(sorted(counts.items()))

    secrets = _resolve_legacy_secrets(
        legacy_secrets,
        env_vars=(
            "VERIFICATION_ENCRYPTION_KEY",
            "REDACTION_ENCRYPTION_KEY",
            "JWT_SECRET_KEY",
        ),
        settings_attrs=(
            "verification_encryption_key",
            "redaction_encryption_key",
            "jwt_secret_key",
        ),
    )

    for entry in sorted(storage_dir.iterdir()):
        if not _is_uuid_dir(entry):
            continue
        for file_path in sorted(entry.iterdir()):
            if (
                file_path.name not in _KNOWN_VERIFICATION_FILES
                or not file_path.is_file()
                or file_path.is_symlink()
            ):
                continue
            blob = file_path.read_bytes()
            if blob.startswith(_TWKAGCM1_MAGIC):
                counts["files_already_current"] += 1
                continue
            if not blob.startswith(_TWKDOC1_MAGIC):
                raise VerificationStorageError(
                    f"Unsupported verification document format: {file_path.name}"
                )
            plaintext = _decrypt_legacy_twkdoc1(blob, secrets)
            resealed = seal_bytes(plaintext)
            counts["files_resealed"] += 1
            if not dry_run:
                partial = file_path.with_suffix(".tmp")
                partial.write_bytes(resealed)
                os.replace(partial, file_path)

    return dict(sorted(counts.items()))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Count legacy records and files without modifying stored data.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    settings = get_settings()
    with Session(get_engine()) as db:
        db_counts = reseal_redaction_placeholders(db, dry_run=args.dry_run)
    file_counts = reseal_verification_files(
        Path(settings.verification_storage_dir), dry_run=args.dry_run
    )
    print(
        json.dumps(
            {"dry_run": args.dry_run, **db_counts, **file_counts},
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
