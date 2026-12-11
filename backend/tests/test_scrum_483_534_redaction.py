"""Tests for SCRUM-483 (outbound redaction filter) and SCRUM-534 (crypto + HMAC)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from unittest.mock import patch

import pytest
from services.llm import outbound
from services.llm.exceptions import OutboundBlockedError
from services.llm.models import LLMMessage, MessageRole
from services.llm.providers.openai import OpenAIProvider
from services.llm.redaction.crypto import (
    RedactionCryptoError,
    hmac_lookup_key,
    open_value,
    seal_value,
)
from services.llm.redaction.detector_rules import RuleBasedDetector
from services.llm.redaction.labels import EntityType
from services.llm.redaction.normalize import lookup_key, normalize
from services.llm.redaction.outbound_filter import build_default_outbound_filter
from services.llm.redaction.store import InMemoryPlaceholderStore, _open, _seal


class _FakeHttpResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_seal_and_open_encrypts_values_and_rejects_tampering() -> None:
    secret = "29901011234567"
    sealed_1 = _seal(secret)
    sealed_2 = _seal(secret)

    assert sealed_1 != secret
    assert secret not in sealed_1
    assert sealed_1 != sealed_2  # random 16-byte nonce per call
    assert _open(sealed_1) == secret
    assert _open(sealed_2) == secret

    # Flip a real byte, not a base64 character: the last character before "="
    # also carries padding bits the decoder ignores, so swapping it could leave
    # the bytes unchanged and make this test flaky.
    raw = bytearray(base64.urlsafe_b64decode(sealed_1))
    raw[-1] ^= 0x01
    tampered = base64.urlsafe_b64encode(bytes(raw)).decode("ascii")
    with pytest.raises(RedactionCryptoError):
        _open(tampered)

    with pytest.raises(RedactionCryptoError):
        open_value(
            seal_value(secret, key="key-one-at-least-16-chars"),
            key="key-two-at-least-16-chars",
        )


def test_lookup_key_is_server_keyed_hmac_not_plain_sha256() -> None:
    nid = "29901011234567"
    norm = normalize(EntityType.NATIONAL_ID, nid)
    plain_sha256 = hashlib.sha256(norm.encode("utf-8")).hexdigest()

    keyed = lookup_key(EntityType.NATIONAL_ID, nid)
    assert len(keyed) == 64
    assert keyed != plain_sha256
    assert keyed == lookup_key(EntityType.NATIONAL_ID, "٢٩٩٠١٠١١٢٣٤٥٦٧")

    other = hmac_lookup_key(
        EntityType.NATIONAL_ID.value, norm, key="different-server-hmac-key"
    )
    assert other != keyed


def test_rule_based_detector_covers_all_entity_types() -> None:
    detector = RuleBasedDetector()
    text = (
        "الموكل أحمد محمود رقمه القومي ٢٩٩٠١٠١١٢٣٤٥٦٧ "
        "وهاتف ٠١٠١٢٣٤٥٦٧٨ وبريد client@tawkeel.eg "
        "وعنوانه شارع التحرير 15 الجيزة."
    )
    spans = detector.detect(text)
    kinds = {s.entity_type for s in spans}
    assert kinds == {
        EntityType.PERSON,
        EntityType.NATIONAL_ID,
        EntityType.PHONE,
        EntityType.EMAIL,
        EntityType.ADDRESS,
    }
    for s in spans:
        assert text[s.start : s.end] == s.text


def test_openai_provider_redacts_restores_and_audits_kinds_only() -> None:
    audited: list[list[str]] = []
    store = InMemoryPlaceholderStore()
    flt = build_default_outbound_filter(
        store=store,
        audit_writer=lambda kinds: audited.append(kinds),
    )
    outbound.register_outbound_filter(flt)
    try:
        provider = OpenAIProvider(
            model_name="gpt-4o-mini",
            api_key="sk-test-secret-key",
            allow_unredacted=False,
        )
        sent_bodies: list[dict] = []

        def _fake_urlopen(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            sent_bodies.append(body)
            resp_json = {
                "id": "chatcmpl-1",
                "model": "gpt-4o-mini",
                "choices": [
                    {
                        "message": {"content": "تم استلام [رقم_قومي_1] و [هاتف_1]."},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            }
            return _FakeHttpResponse(json.dumps(resp_json).encode("utf-8"))

        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res = provider.generate(
                [
                    LLMMessage(
                        role=MessageRole.USER,
                        content="رقمي القومي 29901011234567 وهاتفي 01012345678",
                    )
                ]
            )

        assert len(sent_bodies) == 1
        outbound_text = sent_bodies[0]["messages"][0]["content"]
        assert "29901011234567" not in outbound_text
        assert "01012345678" not in outbound_text
        assert "[رقم_قومي_1]" in outbound_text
        assert "[هاتف_1]" in outbound_text

        # Restored for the user
        assert "29901011234567" in res.content
        assert "01012345678" in res.content

        # Audit records kinds only, never values
        assert audited == [["national_id", "phone"]]
        assert "29901011234567" not in str(audited)
        assert "01012345678" not in str(audited)
    finally:
        outbound.register_outbound_filter(None)


def test_outbound_fails_closed_when_filter_raises_or_missing() -> None:
    class _BrokenFilter:
        def prepare(self, messages):
            raise RuntimeError("detector failure")

    # Missing filter blocks OpenAIProvider construction and prepare_outbound.
    outbound.register_outbound_filter(None)
    with pytest.raises(OutboundBlockedError):
        OpenAIProvider(
            model_name="gpt-4o-mini",
            api_key="sk-test-secret-key",
            allow_unredacted=False,
        )

    # Failing filter blocks before urlopen is ever called.
    outbound.register_outbound_filter(_BrokenFilter())
    try:
        provider = OpenAIProvider(
            model_name="gpt-4o-mini",
            api_key="sk-test-secret-key",
            allow_unredacted=False,
        )
        with patch("urllib.request.urlopen") as mock_urlopen:
            with pytest.raises(OutboundBlockedError):
                provider.generate(
                    [LLMMessage(role=MessageRole.USER, content="29901011234567")]
                )
            mock_urlopen.assert_not_called()
    finally:
        outbound.register_outbound_filter(None)
