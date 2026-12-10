"""Tests for SCRUM-483 (outbound redaction filter) and SCRUM-534 (AES-GCM + HMAC)."""

from __future__ import annotations

import hashlib
import io
import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from services.llm import outbound
from services.llm.exceptions import LLMConfigurationError, OutboundBlockedError
from services.llm.models import LLMMessage, MessageRole
from services.llm.providers.openai import OpenAIProvider
from services.llm.redaction.crypto import (
    RedactionCryptoError,
    hmac_lookup_key,
    open_value,
    require_redaction_keys,
    seal_value,
)
from services.llm.redaction.detector_rules import RuleBasedDetector
from services.llm.redaction.labels import EntityType
from services.llm.redaction.normalize import lookup_key, normalize
from services.llm.redaction.outbound_filter import build_default_outbound_filter
from services.llm.redaction.scope import RedactionScope, redaction_scope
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
    assert sealed_1 != sealed_2  # random 12-byte GCM nonce per call
    assert _open(sealed_1) == secret
    assert _open(sealed_2) == secret

    tampered = sealed_1[:-2] + ("A" if sealed_1[-2] != "A" else "B") + sealed_1[-1]
    with pytest.raises(RedactionCryptoError):
        _open(tampered)

    with pytest.raises(RedactionCryptoError):
        open_value(
            seal_value(secret, key="key-one-at-least-32-characters-long"),
            key="key-two-at-least-32-characters-long",
        )


def test_crypto_never_falls_back_to_jwt_secret_key(monkeypatch) -> None:
    monkeypatch.delenv("REDACTION_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("REDACTION_HMAC_KEY", raising=False)

    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        with pytest.raises(RedactionCryptoError, match="REDACTION_ENCRYPTION_KEY"):
            seal_value("29901011234567")
        with pytest.raises(RedactionCryptoError, match="REDACTION_HMAC_KEY"):
            hmac_lookup_key(EntityType.NATIONAL_ID.value, "29901011234567")
        with pytest.raises(LLMConfigurationError, match="REDACTION_ENCRYPTION_KEY"):
            require_redaction_keys(SimpleNamespace())
    finally:
        get_settings.cache_clear()


def test_rotating_jwt_secret_does_not_affect_redaction_crypto(monkeypatch) -> None:
    sealed = seal_value("29901011234567")
    key_before = lookup_key(EntityType.NATIONAL_ID, "29901011234567")

    monkeypatch.setenv(
        "JWT_SECRET_KEY", "rotated_jwt_secret_key_completely_different_99"
    )
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        assert open_value(sealed) == "29901011234567"
        assert lookup_key(EntityType.NATIONAL_ID, "29901011234567") == key_before
    finally:
        get_settings.cache_clear()


def test_lookup_key_is_server_keyed_hmac_not_plain_sha256() -> None:
    nid = "29901011234567"
    norm = normalize(EntityType.NATIONAL_ID, nid)
    plain_sha256 = hashlib.sha256(norm.encode("utf-8")).hexdigest()

    keyed = lookup_key(EntityType.NATIONAL_ID, nid)
    assert len(keyed) == 64
    assert keyed != plain_sha256
    assert keyed == lookup_key(EntityType.NATIONAL_ID, "٢٩٩٠١٠١١٢٣٤٥٦٧")

    other = hmac_lookup_key(
        EntityType.NATIONAL_ID.value,
        norm,
        key="different-server-hmac-key-min-32chars",
    )
    assert other != keyed


def test_rule_based_detector_covers_all_entity_types_without_false_positives() -> None:
    detector = RuleBasedDetector()
    text = (
        "الموكل أحمد محمود رقمه القومي ٢٩٩٠١٠١١٢٣٤٥٦٧ "
        "وهاتف ٠١٠١٢٣٤٥٦٧٨ وبريد client@tawkeel.eg "
        "وعنوانه شارع التحرير 15 الجيزة."
    )
    spans = detector.detect(text)
    by_kind = {s.entity_type: s.text for s in spans}
    assert set(by_kind) == {
        EntityType.PERSON,
        EntityType.NATIONAL_ID,
        EntityType.PHONE,
        EntityType.EMAIL,
        EntityType.ADDRESS,
    }
    assert by_kind[EntityType.PERSON] == "أحمد محمود"
    for s in spans:
        assert text[s.start : s.end] == s.text

    # Common Arabic legal questions must not trigger false-positive redactions.
    assert detector.detect("ما حكم معاش التقاعد المبكر في القانون المصري؟") == []
    assert detector.detect("هل يجوز للمحامي تقديم مذكرة دفاع أمام المحكمة؟") == []

    # Egyptian addresses using "ش " without a dot and "قرية" must still match.
    street_spans = detector.detect("أسكن في ش التحرير بالدقي")
    assert any(
        s.entity_type is EntityType.ADDRESS and s.text == "ش التحرير بالدقي"
        for s in street_spans
    )
    village_spans = detector.detect("من قرية ميت غمر البلد")
    assert any(
        s.entity_type is EntityType.ADDRESS and s.text == "قرية ميت غمر البلد"
        for s in village_spans
    )


def test_openai_provider_redacts_restores_and_audits_kinds_only(monkeypatch) -> None:
    audited: list[list[str]] = []
    store = InMemoryPlaceholderStore()
    flt = build_default_outbound_filter(
        store=store,
        audit_writer=lambda kinds: audited.append(kinds),
    )
    monkeypatch.setattr(outbound, "_filter", flt)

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


def test_auditing_filter_tracks_only_placeholders_used_in_turn() -> None:
    audited: list[list[str]] = []
    store = InMemoryPlaceholderStore()
    flt = build_default_outbound_filter(
        store=store,
        audit_writer=lambda kinds: audited.append(kinds),
    )
    conv_id = uuid.uuid4()
    with redaction_scope("conversation", conv_id):
        flt.prepare(
            [LLMMessage(role=MessageRole.USER, content="الموكل أحمد محمود 01012345678")]
        )
        # Clean turn with no PII must not re-audit prior-turn kinds.
        flt.prepare([LLMMessage(role=MessageRole.USER, content="ما هي المادة 111؟")])
        # Turn mentioning prior-turn phone without prefix still caught via store.
        call = flt.prepare(
            [LLMMessage(role=MessageRole.USER, content="تواصلوا على 01012345678")]
        )

    assert "[هاتف_1]" in call.messages[0].content
    assert audited == [["person", "phone"], ["phone"]]


def test_outbound_fails_closed_when_filter_or_audit_raises_or_missing(
    monkeypatch,
) -> None:
    class _BrokenFilter:
        def prepare(self, messages):
            raise RuntimeError("detector failure")

    # Missing filter blocks OpenAIProvider construction.
    monkeypatch.setattr(outbound, "_filter", None)
    with pytest.raises(OutboundBlockedError):
        OpenAIProvider(
            model_name="gpt-4o-mini",
            api_key="sk-test-secret-key",
            allow_unredacted=False,
        )

    # Failing filter blocks before urlopen is ever called.
    monkeypatch.setattr(outbound, "_filter", _BrokenFilter())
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

    # Failing audit writer also blocks before urlopen is called (fail-closed).
    def _failing_audit(_kinds):
        raise RuntimeError("audit db down")

    monkeypatch.setattr(
        outbound,
        "_filter",
        build_default_outbound_filter(
            store=InMemoryPlaceholderStore(), audit_writer=_failing_audit
        ),
    )
    with patch("urllib.request.urlopen") as mock_urlopen:
        with pytest.raises(OutboundBlockedError):
            provider.generate(
                [LLMMessage(role=MessageRole.USER, content="29901011234567")]
            )
        mock_urlopen.assert_not_called()


def test_default_audit_writer_fails_closed_when_db_commit_fails(monkeypatch) -> None:
    class _BrokenSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def scalar(self, *_args, **_kwargs):
            return None

        def add(self, _obj) -> None:
            return None

        def flush(self) -> None:
            return None

        def commit(self) -> None:
            raise RuntimeError("audit commit failed")

    flt = build_default_outbound_filter(
        store=InMemoryPlaceholderStore(),
        session_factory=lambda: _BrokenSession(),
    )
    monkeypatch.setattr(outbound, "_filter", flt)
    provider = OpenAIProvider(
        model_name="gpt-4o-mini",
        api_key="sk-test-secret-key",
        allow_unredacted=False,
    )
    with patch("urllib.request.urlopen") as mock_urlopen:
        with pytest.raises(OutboundBlockedError):
            provider.generate(
                [LLMMessage(role=MessageRole.USER, content="هاتفي 01012345678")]
            )
        mock_urlopen.assert_not_called()


def test_open_value_reads_legacy_v1_and_reuses_legacy_placeholder(
    monkeypatch,
) -> None:
    import base64
    import hmac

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

    enc_key = "legacy_redaction_enc_key_at_least_32_chars"
    jwt_key = "legacy_jwt_secret_key_at_least_32_chars_00"
    monkeypatch.setenv("REDACTION_ENCRYPTION_KEY", enc_key)
    monkeypatch.setenv("REDACTION_HMAC_KEY", "new_hmac_key_at_least_32_characters_long")
    monkeypatch.setenv("JWT_SECRET_KEY", jwt_key)
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        assert open_value(_make_legacy_v1("01012345678", enc_key)) == "01012345678"
        assert open_value(_make_legacy_v1("أحمد محمود", jwt_key)) == "أحمد محمود"
    finally:
        get_settings.cache_clear()

    # Existing legacy row with old SHA-256 lookup_key reuses [هاتف_1].
    store = InMemoryPlaceholderStore()
    scope_id = uuid.uuid4()
    with redaction_scope("conversation", scope_id) as scope:
        store.get_or_create(scope, EntityType.PHONE, "01012345678", "legacy-sha256")
        flt = build_default_outbound_filter(store=store)
        call = flt.prepare([LLMMessage.user("اتصل بي على 01012345678")])
    assert call.messages[0].content == "اتصل بي على [هاتف_1]"
    assert len(store.load(RedactionScope("conversation", scope_id))) == 1
