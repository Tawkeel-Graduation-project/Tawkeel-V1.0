"""Cryptographic helpers for SCRUM-534 (AES-256-GCM values + HMAC lookup keys).

Uses ``cryptography`` (HKDF-SHA256 key derivation + AES-256-GCM authenticated
encryption with a 12-byte random nonce) and strict key separation: dedicated
redaction keys never fall back to ``JWT_SECRET_KEY``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from services.llm.exceptions import LLMConfigurationError

_VERSION_PREFIX = b"agcm1:"
_NONCE_LEN = 12
_TAG_LEN = 16
_AAD = b"tawkeel:redaction:placeholder:v1"
_ENC_INFO = b"tawkeel:redaction:aes256gcm:v1"
_HMAC_INFO = b"tawkeel:redaction:hmac-sha256:v1"

# Read-only legacy format; remove after re-seal job (SCRUM-616, target 2027-01-15).
_LEGACY_VERSION_PREFIX = b"v1:"
_LEGACY_NONCE_LEN = 16
_LEGACY_MAC_LEN = 32
_LEGACY_ENC_DOMAIN = b"tawkeel:redaction:enc:v1"


class RedactionCryptoError(RuntimeError):
    """Raised when sealing, opening, or keying redaction data fails."""


def _validate_raw_secret(raw: str, *, label: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) < 32 or cleaned.startswith("replace_with"):
        raise RedactionCryptoError(
            f"{label} must be configured with at least 32 characters"
        )
    return cleaned


def _resolve_key(
    explicit_key: str | None,
    *,
    env_var: str,
    settings_attr: str,
    info: bytes,
) -> bytes:
    """Derive a 32-byte HKDF key strictly from the named dedicated secret."""
    if explicit_key is not None:
        raw = _validate_raw_secret(explicit_key, label=env_var)
    else:
        raw = os.environ.get(env_var, "").strip()
        if not raw:
            try:
                from app.core.config import get_settings

                val = getattr(get_settings(), settings_attr, None)
                if val is not None and hasattr(val, "get_secret_value"):
                    raw = val.get_secret_value().strip()
            except Exception:
                raw = ""
        raw = _validate_raw_secret(raw, label=env_var)

    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=info,
    ).derive(raw.encode("utf-8"))


def _read_setting_secret(settings: Any, attr: str, env_var: str) -> str:
    val = getattr(settings, attr, None)
    if val is not None and hasattr(val, "get_secret_value"):
        raw = val.get_secret_value().strip()
        if raw:
            return raw
    return os.environ.get(env_var, "").strip()


def require_redaction_keys(settings: Any) -> None:
    """Ensure dedicated redaction encryption & HMAC keys are configured."""
    for attr, env_var in (
        ("redaction_encryption_key", "REDACTION_ENCRYPTION_KEY"),
        ("redaction_hmac_key", "REDACTION_HMAC_KEY"),
    ):
        raw = _read_setting_secret(settings, attr, env_var)
        try:
            _validate_raw_secret(raw, label=env_var)
        except RedactionCryptoError as exc:
            raise LLMConfigurationError(
                f"{env_var} (min 32 chars) is required for outbound redaction"
            ) from exc


def seal_value(value: str, *, key: str | None = None) -> str:
    """Encrypt and authenticate ``value`` with AES-256-GCM for ``original_value``."""
    if not isinstance(value, str):
        raise RedactionCryptoError("Value to seal must be a string")
    aes_key = _resolve_key(
        key,
        env_var="REDACTION_ENCRYPTION_KEY",
        settings_attr="redaction_encryption_key",
        info=_ENC_INFO,
    )
    nonce = os.urandom(_NONCE_LEN)
    ciphertext = AESGCM(aes_key).encrypt(nonce, value.encode("utf-8"), _AAD)
    return base64.urlsafe_b64encode(_VERSION_PREFIX + nonce + ciphertext).decode(
        "ascii"
    )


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


def _legacy_candidates(explicit_key: str | None) -> list[bytes]:
    if explicit_key is not None:
        if len(explicit_key.strip()) < 16:
            raise RedactionCryptoError("Encryption key must be at least 16 characters")
        return [hashlib.sha256(explicit_key.encode("utf-8")).digest()]

    raws: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        cleaned = candidate.strip()
        if len(cleaned) >= 16 and cleaned not in seen:
            seen.add(cleaned)
            raws.append(cleaned)

    _add(os.environ.get("REDACTION_ENCRYPTION_KEY", ""))
    _add(os.environ.get("JWT_SECRET_KEY", ""))
    try:
        from app.core.config import get_settings

        settings = get_settings()
        for attr in ("redaction_encryption_key", "jwt_secret_key"):
            val = getattr(settings, attr, None)
            if val is not None and hasattr(val, "get_secret_value"):
                _add(val.get_secret_value())
    except Exception:
        pass

    return [
        hmac.new(raw.encode("utf-8"), _LEGACY_ENC_DOMAIN, hashlib.sha256).digest()
        for raw in raws
    ]


def _open_legacy_v1(raw: bytes, *, key: str | None) -> str:
    min_len = len(_LEGACY_VERSION_PREFIX) + _LEGACY_NONCE_LEN + _LEGACY_MAC_LEN
    if len(raw) < min_len:
        raise RedactionCryptoError("Invalid sealed value envelope")

    offset = len(_LEGACY_VERSION_PREFIX)
    nonce = raw[offset : offset + _LEGACY_NONCE_LEN]
    mac = raw[offset + _LEGACY_NONCE_LEN : offset + _LEGACY_NONCE_LEN + _LEGACY_MAC_LEN]
    ciphertext = raw[offset + _LEGACY_NONCE_LEN + _LEGACY_MAC_LEN :]

    for master in _legacy_candidates(key):
        enc_key = hmac.new(master, b"enc:" + nonce, hashlib.sha256).digest()
        mac_key = hmac.new(master, b"mac:" + nonce, hashlib.sha256).digest()
        expected_mac = hmac.new(
            mac_key, _LEGACY_VERSION_PREFIX + nonce + ciphertext, hashlib.sha256
        ).digest()
        if hmac.compare_digest(mac, expected_mac):
            stream = _legacy_keystream(enc_key, nonce, len(ciphertext))
            plaintext = bytes(a ^ b for a, b in zip(ciphertext, stream))
            try:
                return plaintext.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RedactionCryptoError("Corrupted sealed value payload") from exc

    raise RedactionCryptoError("Sealed value authentication failed")


def open_value(stored: str, *, key: str | None = None) -> str:
    """Verify authenticity and decrypt ``stored`` from ``original_value``."""
    try:
        raw = base64.urlsafe_b64decode(stored.encode("ascii"))
    except Exception as exc:
        raise RedactionCryptoError("Malformed sealed value") from exc

    if raw.startswith(_VERSION_PREFIX):
        min_len = len(_VERSION_PREFIX) + _NONCE_LEN + _TAG_LEN
        if len(raw) < min_len:
            raise RedactionCryptoError("Invalid sealed value envelope")

        offset = len(_VERSION_PREFIX)
        nonce = raw[offset : offset + _NONCE_LEN]
        ciphertext = raw[offset + _NONCE_LEN :]

        aes_key = _resolve_key(
            key,
            env_var="REDACTION_ENCRYPTION_KEY",
            settings_attr="redaction_encryption_key",
            info=_ENC_INFO,
        )
        try:
            plaintext = AESGCM(aes_key).decrypt(nonce, ciphertext, _AAD)
            return plaintext.decode("utf-8")
        except (InvalidTag, ValueError, UnicodeDecodeError) as exc:
            raise RedactionCryptoError("Sealed value decryption failed") from exc

    if raw.startswith(_LEGACY_VERSION_PREFIX):
        return _open_legacy_v1(raw, key=key)

    raise RedactionCryptoError("Invalid sealed value envelope")


def hmac_lookup_key(
    entity_type: str, normalized_value: str, *, key: str | None = None
) -> str:
    """Compute a 64-char hex HMAC-SHA256 lookup key for a normalized value."""
    hmac_key = _resolve_key(
        key,
        env_var="REDACTION_HMAC_KEY",
        settings_attr="redaction_hmac_key",
        info=_HMAC_INFO,
    )
    msg = f"{entity_type}:{normalized_value}".encode("utf-8")
    return hmac.new(hmac_key, msg, hashlib.sha256).hexdigest()
