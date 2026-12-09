"""Cryptographic helpers for SCRUM-534 (encrypted values + HMAC lookup keys).

Uses authenticated Encrypt-then-MAC (HMAC-SHA256 + SHA-256 CTR keystream)
with a 16-byte random nonce per sealed value, requiring no external crypto
dependencies.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets

_VERSION_PREFIX = b"v1:"
_NONCE_LEN = 16
_MAC_LEN = 32


class RedactionCryptoError(RuntimeError):
    """Raised when sealing, opening, or keying redaction data fails."""


def _resolve_secret(env_var: str, domain: bytes) -> bytes:
    """Resolve a 32-byte domain-separated key from env or settings."""
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        try:
            from app.core.config import get_settings

            settings = get_settings()
            attr = env_var.lower()
            val = getattr(settings, attr, None)
            if val is not None and hasattr(val, "get_secret_value"):
                raw = val.get_secret_value().strip()
            if not raw and settings.redaction_encryption_key is not None:
                raw = settings.redaction_encryption_key.get_secret_value().strip()
            if not raw:
                raw = settings.jwt_secret_key.get_secret_value().strip()
        except Exception:
            raw = os.environ.get("JWT_SECRET_KEY", "").strip()

    if len(raw) < 16:
        raise RedactionCryptoError(
            f"{env_var} (or fallback server secret) must be at least 16 characters"
        )
    return hmac.new(raw.encode("utf-8"), domain, hashlib.sha256).digest()


def seal_value(value: str, *, key: str | None = None) -> str:
    """Encrypt and authenticate ``value`` for storage in ``original_value``."""
    if not isinstance(value, str):
        raise RedactionCryptoError("Value to seal must be a string")
    if key is not None:
        if len(key.strip()) < 16:
            raise RedactionCryptoError("Encryption key must be at least 16 characters")
        master = hashlib.sha256(key.encode("utf-8")).digest()
    else:
        master = _resolve_secret(
            "REDACTION_ENCRYPTION_KEY", b"tawkeel:redaction:enc:v1"
        )

    nonce = secrets.token_bytes(_NONCE_LEN)
    enc_key = hmac.new(master, b"enc:" + nonce, hashlib.sha256).digest()
    mac_key = hmac.new(master, b"mac:" + nonce, hashlib.sha256).digest()

    plaintext = value.encode("utf-8")
    blocks: list[bytes] = []
    counter = 0
    produced = 0
    while produced < len(plaintext):
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(8, "big")).digest()
        blocks.append(block)
        produced += len(block)
        counter += 1
    stream = b"".join(blocks)[: len(plaintext)]

    ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream))
    mac = hmac.new(
        mac_key, _VERSION_PREFIX + nonce + ciphertext, hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(_VERSION_PREFIX + nonce + mac + ciphertext).decode(
        "ascii"
    )


def open_value(stored: str, *, key: str | None = None) -> str:
    """Verify authenticity and decrypt ``stored`` from ``original_value``."""
    try:
        raw = base64.urlsafe_b64decode(stored.encode("ascii"))
    except Exception as exc:
        raise RedactionCryptoError("Malformed sealed value") from exc

    min_len = len(_VERSION_PREFIX) + _NONCE_LEN + _MAC_LEN
    if len(raw) < min_len or not raw.startswith(_VERSION_PREFIX):
        raise RedactionCryptoError("Invalid sealed value envelope")

    offset = len(_VERSION_PREFIX)
    nonce = raw[offset : offset + _NONCE_LEN]
    mac = raw[offset + _NONCE_LEN : offset + _NONCE_LEN + _MAC_LEN]
    ciphertext = raw[offset + _NONCE_LEN + _MAC_LEN :]

    if key is not None:
        if len(key.strip()) < 16:
            raise RedactionCryptoError("Encryption key must be at least 16 characters")
        master = hashlib.sha256(key.encode("utf-8")).digest()
    else:
        master = _resolve_secret(
            "REDACTION_ENCRYPTION_KEY", b"tawkeel:redaction:enc:v1"
        )

    enc_key = hmac.new(master, b"enc:" + nonce, hashlib.sha256).digest()
    mac_key = hmac.new(master, b"mac:" + nonce, hashlib.sha256).digest()

    expected_mac = hmac.new(
        mac_key, _VERSION_PREFIX + nonce + ciphertext, hashlib.sha256
    ).digest()
    if not hmac.compare_digest(mac, expected_mac):
        raise RedactionCryptoError("Sealed value authentication failed")

    blocks: list[bytes] = []
    counter = 0
    produced = 0
    while produced < len(ciphertext):
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(8, "big")).digest()
        blocks.append(block)
        produced += len(block)
        counter += 1
    stream = b"".join(blocks)[: len(ciphertext)]
    plaintext = bytes(a ^ b for a, b in zip(ciphertext, stream))
    try:
        return plaintext.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RedactionCryptoError("Corrupted sealed value payload") from exc


def hmac_lookup_key(
    entity_type: str, normalized_value: str, *, key: str | None = None
) -> str:
    """Compute a 64-char hex HMAC-SHA256 lookup key for a normalized value."""
    if key is not None:
        if len(key.strip()) < 16:
            raise RedactionCryptoError("HMAC key must be at least 16 characters")
        hmac_key = hashlib.sha256(key.encode("utf-8")).digest()
    else:
        hmac_key = _resolve_secret("REDACTION_HMAC_KEY", b"tawkeel:redaction:hmac:v1")
    msg = f"{entity_type}:{normalized_value}".encode("utf-8")
    return hmac.new(hmac_key, msg, hashlib.sha256).hexdigest()
