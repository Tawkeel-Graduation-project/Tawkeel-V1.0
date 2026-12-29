"""Tests for SCRUM-483 (outbound redaction filter) and SCRUM-534 (AES-GCM + HMAC)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import time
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

    # Flip a real byte, not a base64 character: the last character before "="
    # also carries padding bits the decoder ignores, so swapping it could leave
    # the bytes unchanged and make this test flaky.
    for sample in (secret, "01012345678", "a@b.eg"):
        sealed = _seal(sample)
        raw = bytearray(base64.urlsafe_b64decode(sealed))
        raw[len(raw) // 2] ^= 0x01
        tampered = base64.urlsafe_b64encode(bytes(raw)).decode("ascii")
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

    # Phone numbers without +/00 or leading 0 must still be detected as PHONE.
    for phone in (
        "201012345678",
        "0201012345678",
        "1012345678",
        "0020-010-1234-5678",
        "+20 10 1234 5678",
        "01012345678",
    ):
        found = detector.detect(f"رقمي {phone}")
        assert any(
            s.entity_type is EntityType.PHONE and s.text == phone for s in found
        ), phone

    # National IDs starting with 2 must remain NATIONAL_ID, not PHONE.
    nid_spans = detector.detect("الرقم القومي 29901011234567")
    assert [s.entity_type for s in nid_spans] == [EntityType.NATIONAL_ID]

    # Single-word names preceded by a role or honorific must be redacted.
    role_spans = detector.detect("المتهم أحمد يعمل في شركة")
    assert [(s.entity_type, s.text) for s in role_spans] == [
        (EntityType.PERSON, "أحمد")
    ]
    def_spans = detector.detect("المدعي عليه كريم حضر الجلسة")
    assert [(s.entity_type, s.text) for s in def_spans] == [(EntityType.PERSON, "كريم")]
    surname_spans = detector.detect("الموكل أحمد السيد حضر الجلسة")
    assert [(s.entity_type, s.text) for s in surname_spans] == [
        (EntityType.PERSON, "أحمد السيد")
    ]
    assert [
        (s.entity_type, s.text) for s in detector.detect("السيدة شهد محمود اتصلت بي")
    ] == [(EntityType.PERSON, "شهد محمود")]
    assert [(s.entity_type, s.text) for s in detector.detect("الموكل شهد أحمد")] == [
        (EntityType.PERSON, "شهد أحمد")
    ]
    assert [(s.entity_type, s.text) for s in detector.detect("الأستاذ طالب حسن")] == [
        (EntityType.PERSON, "طالب حسن")
    ]

    # Ordinary legal phrases after a role (adjectives with «ال», entities, verbs)
    # must not be misclassified as person names.
    for legal_phrase in (
        "رفع المدعي العام دعوى ضد الشركة",
        "المتهم الأول اعترف بالجريمة",
        "المحامي العام أحال القضية",
        "الشاهد الوحيد في القضية",
        "المدعى عليه شركة الأمل للتجارة",
        "المتهم هرب",
        "المحامي سيتواصل معي",
    ):
        assert detector.detect(legal_phrase) == [], legal_phrase


def test_rule_based_detector_matches_sentence_final_and_punctuated_emails() -> None:
    """Regression test for RT-002 (SCRUM-481 / PR #539): trailing '.' after emails."""
    detector = RuleBasedDetector()
    cases = [
        ("تواصل معنا على hala.mansour@example.com.", "hala.mansour@example.com"),
        ("راسلني على hala.mansour@example.com. شكراً لك", "hala.mansour@example.com"),
        ("البريد hala.mansour@example.com...", "hala.mansour@example.com"),
        (
            "العنوان الإلكتروني user@mail.tawkeel.edu.eg.",
            "user@mail.tawkeel.edu.eg",
        ),
        ("بريد: (hala.mansour@example.com)،", "hala.mansour@example.com"),
        ('البريد "a@b.eg"؛', "a@b.eg"),
        ("client@tawkeel.eg!", "client@tawkeel.eg"),
        ("client@tawkeel.eg?", "client@tawkeel.eg"),
    ]
    for text, expected in cases:
        spans = [s for s in detector.detect(text) if s.entity_type is EntityType.EMAIL]
        assert [s.text for s in spans] == [expected], text
        assert text[spans[0].start : spans[0].end] == expected

    # Full outbound filter prepare + restore roundtrip preserves trailing period.
    store = InMemoryPlaceholderStore()
    flt = build_default_outbound_filter(store=store)
    raw = "تواصل معنا على hala.mansour@example.com."
    with redaction_scope("conversation", uuid.uuid4()):
        call = flt.prepare([LLMMessage(role=MessageRole.USER, content=raw)])
        outbound_text = call.messages[0].content
        assert "hala.mansour@example.com" not in outbound_text
        assert outbound_text == "تواصل معنا على [بريد_1]."
        assert call.restore(outbound_text) == raw


def test_rule_based_detector_fails_closed_on_email_suffixes_and_punycode_tlds() -> None:
    """PR #563 review: trailing .digits/symbols, typo domains, joined emails
    (including dot-joined and hyphen-joined punycode), Arabic-Indic local-part
    digits, and punycode TLDs (encoded .مصر)."""
    detector = RuleBasedDetector()

    cases = [
        (
            "راسلني على hala@example.com.2024 أو user@example.com.1",
            ["hala@example.com", "user@example.com"],
        ),
        ("hala@example.com2024", ["hala@example.com"]),
        ("foo@bar.com1", ["foo@bar.com"]),
        ("a@b.com-ثم اتصل", ["a@b.com"]),
        ("client@tawkeel.eg+رقم", ["client@tawkeel.eg"]),
        ("user@example.com_note", ["user@example.com"]),
        ("user@example.com%20", ["user@example.com"]),
        ("hala@example..com", ["hala@example..com"]),
        ("hala@-example.com", ["hala@-example.com"]),
        ("hala@example-.com", ["hala@example-.com"]),
        ("a@b.com-c@d.com", ["a@b.com", "c@d.com"]),
        ("a@sub.mail.com-c@d.com", ["a@sub.mail.com", "c@d.com"]),
        ("a@b.com_c@d.com", ["a@b.com", "c@d.com"]),
        ("a@b.com.c@d.com", ["a@b.com", "c@d.com"]),
        ("a@b.com.ab@d.com", ["a@b.com", "ab@d.com"]),
        ("a@b.com.ab1@d.com", ["a@b.com", "ab1@d.com"]),
        ("a@b.com.xn--a@c.com", ["a@b.com", "xn--a@c.com"]),
        ("a@b.com.hala٢٠٢٤@d.com", ["a@b.com", "hala٢٠٢٤@d.com"]),
        ("a@b.com.ab@d.com.ef@g.com", ["a@b.com", "ab@d.com", "ef@g.com"]),
        ("a@b.123.ab@d.com", ["a@b.123", "ab@d.com"]),
        ("a@b.c.ab@d.com", ["a@b.c", "ab@d.com"]),
        ("user@mail.example.com@twitter", ["user@mail.example.com"]),
        ("user@mail.tawkeel.eg@handle", ["user@mail.tawkeel.eg"]),
        ("user@example.com.eg@notanemail", ["user@example.com.eg"]),
        ("user@mail.example.com2024@notanemail", ["user@mail.example.com"]),
        ("user@mail.xn--wgbh1c.com@twitter", ["user@mail.xn--wgbh1c.com"]),
        ("user@example.xn--wgbh1c-c@d.com", ["user@example.xn--wgbh1c", "c@d.com"]),
        (
            "user@example.xn--wgbh1c-reply@example.com",
            ["user@example.xn--wgbh1c", "reply@example.com"],
        ),
        ("foo@bar.XN--WGBH1C-test@evil.com", ["foo@bar.XN--WGBH1C", "test@evil.com"]),
        ("a@b.xn--wgbh1c--c@d.com", ["a@b.xn--wgbh1c", "c@d.com"]),
        ("a@b.com+c@d.com", ["a@b.com", "c@d.com"]),
        ("a@b.com-ثم-c@d.com", ["a@b.com", "c@d.com"]),
        ("hala٢٠٢٤@example.com", ["hala٢٠٢٤@example.com"]),
        ("a@xn--p1ai.xn--p1ai", ["a@xn--p1ai.xn--p1ai"]),
        ("بريد info@gov.xn--wgbh1c.", ["info@gov.xn--wgbh1c"]),
        ("INFO@GOV.XN--WGBH1C", ["INFO@GOV.XN--WGBH1C"]),
        ("user@example.xn--wgbh1c-ثم", ["user@example.xn--wgbh1c"]),
        ("foo@bar.com.xn--", ["foo@bar.com"]),
    ]
    for text, expected in cases:
        spans = [s for s in detector.detect(text) if s.entity_type is EntityType.EMAIL]
        assert [s.text for s in spans] == expected, text
        for span in spans:
            assert text[span.start : span.end] == span.text

    # Multi-label ambiguous joined emails still produce two masked spans with
    # zero plaintext domain leak.
    for ambiguous, leaked_domains in (
        ("hala.mansour@example.com.omar.ali@example.org", ("@example.org",)),
        ("a@b.com.ab.cd@e.com", ("@e.com",)),
        ("foo@bar.xn--wgbh1c-a-b@d.com", ("@d.com",)),
    ):
        spans = [
            s for s in detector.detect(ambiguous) if s.entity_type is EntityType.EMAIL
        ]
        assert len(spans) == 2, ambiguous
        for domain in leaked_domains:
            assert any(domain in s.text for s in spans), ambiguous

    store = InMemoryPlaceholderStore()
    flt = build_default_outbound_filter(store=store)
    raw = (
        "راسلني على hala@example.com.2024 أو a@b.com-c@d.com "
        "أو hala٢٠٢٤@example.com أو user@example.xn--wgbh1c-c@d.com"
    )
    with redaction_scope("conversation", uuid.uuid4()):
        call = flt.prepare([LLMMessage(role=MessageRole.USER, content=raw)])
        outbound_text = call.messages[0].content
        for leaked in (
            "hala@example.com",
            "a@b.com",
            "c@d.com",
            "@d.com",
            "hala٢٠٢٤@example.com",
            "user@example.xn--wgbh1c",
        ):
            assert leaked not in outbound_text
        assert (
            outbound_text == "راسلني على [بريد_1].2024 أو [بريد_2]-[بريد_3] "
            "أو [بريد_4] أو [بريد_5]-[بريد_3]"
        )
        assert call.restore(outbound_text) == raw

    # Pre-mapped email followed by a dot-joined copy must not leak the domain.
    store2 = InMemoryPlaceholderStore()
    flt2 = build_default_outbound_filter(store=store2)
    raw2 = "user@example.com ثم hala@example.com.user@example.com"
    with redaction_scope("conversation", uuid.uuid4()):
        call2 = flt2.prepare([LLMMessage(role=MessageRole.USER, content=raw2)])
        assert call2.messages[0].content == "[بريد_1] ثم [بريد_2].[بريد_1]"
        assert "@example.com" not in call2.messages[0].content
        assert call2.restore(call2.messages[0].content) == raw2

    # Linear-time safety on 40k-char hostile inputs.
    for hostile in (
        "a@" + "a." * 20000 + "1",
        "a@" + "a-" * 20000,
        "a@b." * 10000,
        "a.a.a." * 7000,
        "a@" + "b.xn--a" * 5000 + "!",
        "a@" + "b." * 10000 + "c@d.com",
        "a@b.xn--a" + "-" * 20000 + "a@d.com",
        "a@b.xn--a" + "-" * 20000 + ".foo@d.com",
    ):
        t0 = time.perf_counter()
        detector.detect(hostile)
        assert time.perf_counter() - t0 < 0.5


def test_rule_based_detector_rejects_malformed_email_domains() -> None:
    """Truly invalid TLDs must not match (typo domains fail closed above)."""
    detector = RuleBasedDetector()
    for bad in (
        "foo@bar.123",
        "foo@bar.a1",
        "foo@bar.xn--",
        "foo@bar.xn---",
        "foo@bar.xn---abc",
        "foo@bar.XN--",
        "foo@bar.XN---",
    ):
        email_spans = [
            s for s in detector.detect(bad) if s.entity_type is EntityType.EMAIL
        ]
        assert email_spans == [], bad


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


def test_open_value_rejects_legacy_v1_and_reuses_placeholder(
    monkeypatch,
) -> None:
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
        with pytest.raises(RedactionCryptoError, match="Invalid sealed value envelope"):
            open_value(_make_legacy_v1("01012345678", enc_key))
        with pytest.raises(RedactionCryptoError, match="Invalid sealed value envelope"):
            open_value(_make_legacy_v1("أحمد محمود", jwt_key))
    finally:
        get_settings.cache_clear()

    # Existing legacy row with old SHA-256 lookup_key reuses [هاتف_1].
    store = InMemoryPlaceholderStore()
    scope_id = uuid.uuid4()
    with redaction_scope("conversation", scope_id) as scope:
        legacy_row = store.get_or_create(
            scope, EntityType.PHONE, "01012345678", "legacy-sha256"
        )
        reused_row = store.get_or_create(
            scope, EntityType.PHONE, "٠١٠١٢٣٤٥٦٧٨", "new-hmac-key"
        )
        assert reused_row == legacy_row
        flt = build_default_outbound_filter(store=store)
        call = flt.prepare([LLMMessage.user("اتصل بي على 01012345678")])
    assert call.messages[0].content == "اتصل بي على [هاتف_1]"
    assert len(store.load(RedactionScope("conversation", scope_id))) == 1


def test_allow_unredacted_skips_filter_when_redaction_keys_unset(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    import app.main as app_main
    from app.core.config import Settings, get_settings

    monkeypatch.delenv("REDACTION_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("REDACTION_HMAC_KEY", raising=False)
    get_settings.cache_clear()

    orig_settings = app_main.settings
    orig_filter = outbound.get_outbound_filter()
    fake_settings = Settings(
        _env_file=None,
        database_url="postgresql://test_user:test_password@localhost/test_database",
        jwt_secret_key="abcdefgh" * 4,
        verification_encryption_key="test_verification_encryption_key_at_least_32_chars_sep",
        llm_provider="openai",
        openai_api_key="sk-test-secret-key",
        openai_model="gpt-4o-mini",
        llm_allow_unredacted=True,
        llm_prices={"gpt-4o-mini": {"input_per_1m_usd": 1, "output_per_1m_usd": 2}},
        llm_monthly_budget_usd=5,
        model_warmup=False,
    )
    app_main.settings = fake_settings
    outbound.register_outbound_filter(
        build_default_outbound_filter(store=InMemoryPlaceholderStore())
    )
    try:
        with TestClient(app_main.app) as client:
            assert client.get("/health").status_code == 200
        assert outbound.get_outbound_filter() is None

        provider = OpenAIProvider(
            model_name="gpt-4o-mini",
            api_key="sk-test-secret-key",
            allow_unredacted=True,
        )
        resp_json = {
            "id": "chatcmpl-unredacted",
            "model": "gpt-4o-mini",
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
        }
        with patch(
            "urllib.request.urlopen",
            return_value=_FakeHttpResponse(json.dumps(resp_json).encode("utf-8")),
        ):
            res = provider.generate(
                [LLMMessage(role=MessageRole.USER, content="هاتفي 01012345678")]
            )
        assert res.content == "ok"
    finally:
        app_main.settings = orig_settings
        outbound.register_outbound_filter(orig_filter)
        get_settings.cache_clear()


# --- SCRUM-481: names, full addresses, landlines, car plates -----------------


def test_scrum_481_landlines_and_hotline_traps() -> None:
    detector = RuleBasedDetector()
    for phone in (
        "02 2345 6789",
        "02-2345-6789",
        "(02) 23456789",
        "02.2345.6789",
        "02/23456789",
        "020223456789",
        "+20 2 2345 6789",
        "0020 02 2345 6789",
        "03 4871234",
        "013 3221234",
        "040 3312345",
        "050 2234567",
        "062 3345678",
        "088 2312345",
        "095 2371234",
        "٠٢ ٢٣٤٥ ٦٧٨٩",
    ):
        spans = detector.detect(f"التليفون الأرضي {phone}.")
        assert [(s.entity_type, s.text) for s in spans] == [(EntityType.PHONE, phone)]

    # Colon after a phone number (not a HH:MM time) must still be caught.
    assert [
        (s.entity_type, s.text) for s in detector.detect("رقمي 01012345678: اتصل بيا")
    ] == [(EntityType.PHONE, "01012345678")]
    assert [
        (s.entity_type, s.text) for s in detector.detect("الأرضي 02 2345 6789: شغال")
    ] == [(EntityType.PHONE, "02 2345 6789")]

    for trap in (
        "قدمت شكوى على الخط الساخن 19588 ومحدش رد.",
        "رقم الشكوى في جهاز حماية المستهلك 20250012345.",
        "رقم الفاتورة 12345678901234 والمبلغ 4999 جنيه.",
        "رقم داخلي 070 1234567.",
        "تسلسل 02 1234 56789.",
        "يوم 02/12/2025 14:30",
        "بتاريخ 02.12.2025 1400",
    ):
        assert detector.detect(trap) == [], trap


def test_scrum_481_car_plates_detected_with_exact_offsets() -> None:
    detector = RuleBasedDetector()
    for plate in (
        "ن ص ط ٤٥٦٧",
        "أ ب ج 1234",
        "س م ر ٩٨٧",
        "ق ع ل ٥٢٣١",
        "ب ه 1234",
        "أ\u00a0ب\u00a0ج\u00a01234",
        "أ-ب-ج-1234",
        "أ ب ج1234",
        "أ ب ج\n1234",
        "أ/ب/ج/1234",
        "أَ بَ جَ 1234",
        "أ\u200b ب ج 1234",
        "أ\u200bب ج 1234",
        "أ\u202e ب ج 1234",
    ):
        text = f"رقم لوحة السيارة {plate} أمام المبنى."
        spans = [
            s for s in detector.detect(text) if s.entity_type is EntityType.CAR_PLATE
        ]
        assert len(spans) == 1, repr(plate)
        assert spans[0].text == plate
        assert text[spans[0].start : spans[0].end] == plate

    # Proclitic and compact cue-word plates.
    assert [s.text for s in detector.detect("وأ ب ج 1234")] == ["أ ب ج 1234"]
    assert [s.text for s in detector.detect("عربيتي أبج 1234")] == ["أبج 1234"]
    assert [s.text for s in detector.detect("اللوحة أبج 1234")] == ["أبج 1234"]
    assert [s.text for s in detector.detect("السيارة أبج 1234")] == ["أبج 1234"]
    # Preposition "في" must never be split into a plate letter.
    assert [s.text for s in detector.detect("السيارة في أ ب 1234")] == ["أ ب 1234"]
    assert detector.detect("في س 1234") == []
    assert detector.detect("في\nب\n1234") == []
    # Everyday vehicle descriptions and tatweel must never be flagged as plates.
    for trap in (
        "عربيتي أ ـ ـ ب 1234",
        "سيارة نقل 2020",
        "سيارة جيب 2022",
        "عربية دفع 2024",
        "ميكروباص خط 100",
        "عربيتي في 1234",
        "عربية ده 2024",
        "لوحة كل 1234",
    ):
        assert detector.detect(trap) == [], trap


def test_scrum_481_full_addresses_and_idiom_neutralization() -> None:
    detector = RuleBasedDetector()
    for addr in (
        "١٤ شارع النصر، المعادي، القاهرة",
        "عمارة ٧ ش الجلاء، طنطا",
        "٣ شارع الجمهورية، المنصورة",
        "برج النيل، الدور الخامس، شقة ١٢، الزمالك",
        "١٠ ش البحر، الإسكندرية",
        "المنطقة العاشرة، مدينة نصر، جنب مسجد النور",
        "٢٥ طريق مصر إسكندرية الصحراوي، مصنع رقم ٤",
        "قرية الرحمة، مركز قطور، الغربية",
        "شارع 26 يوليو، الزمالك، القاهرة",
        "شارع 15 مايو، حلوان",
        "شارع 50، مدينة نصر",
        "ش 10 التحرير",
        "حي 6 أكتوبر، الجيزة",
        "المنطقة 10، مدينة نصر",
        "برج 5، المعادي",
        "شارع 9، المعادي، القاهرة",
        "عمارة 7، المعادي",
        "14 شارع د. أحمد زويل، الدقي، الجيزة",
        "14 شارع بريد الجمهورية، طنطا",
        "برج بريد القاهرة، الدور 3، المعادي",
        "حى النصر، مدينة نصر",
        "ش.النصر، المعادي",
        "14 شارع\u00a0النصر، المعادي",
        "برج النيل، عمارة 5، الدور 3، شقة 12، المعادي، القاهرة",
        "١٤ شارع النصر، حدائق القبة، القاهرة",
        "14 شارع النصر\nالمعادي\nالقاهرة",
    ):
        text = f"عنواني {addr}."
        spans = [
            s for s in detector.detect(text) if s.entity_type is EntityType.ADDRESS
        ]
        assert [s.text for s in spans] == [addr], repr(addr)

    # Idiom "عن طريق" terminates a preceding address cleanly with 1-to-1 offsets.
    assert [
        (s.entity_type, s.text) for s in detector.detect("١٤ شارع النصر عن طريق البريد")
    ] == [(EntityType.ADDRESS, "١٤ شارع النصر")]

    # Idiom "عن طريق" / "سلوك طريق" is ignored without swallowing a later address.
    mixed = (
        "أرسلت الإنذار عن طريق البريد، "
        "وعنواني ٥ شارع النصر، المعادي، وهاتفي 01012345678"
    )
    spans = detector.detect(mixed)
    assert [
        (s.entity_type, s.text) for s in spans if s.entity_type is EntityType.ADDRESS
    ] == [(EntityType.ADDRESS, "٥ شارع النصر، المعادي")]
    assert [
        (s.entity_type, s.text) for s in spans if s.entity_type is EntityType.PHONE
    ] == [(EntityType.PHONE, "01012345678")]
    assert detector.detect("يمكن سلوك طريق التظلم الإداري.") == []

    # Car plate starting with "ش" must not be misclassified as an address.
    plate_spans = detector.detect("ش أ ب 1234")
    assert [(s.entity_type, s.text) for s in plate_spans] == [
        (EntityType.CAR_PLATE, "ش أ ب 1234")
    ]

    # Continuation segment keeps place before inline stop word or structured span.
    inline_stop = detector.detect("١٤ شارع النصر، المعادي وهاتفي 01012345678")
    assert [(s.entity_type, s.text) for s in inline_stop] == [
        (EntityType.ADDRESS, "١٤ شارع النصر، المعادي"),
        (EntityType.PHONE, "01012345678"),
    ]
    adj_phone = detector.detect("عنواني 14 شارع النصر 01012345678")
    assert [(s.entity_type, s.text) for s in adj_phone] == [
        (EntityType.ADDRESS, "14 شارع النصر"),
        (EntityType.PHONE, "01012345678"),
    ]

    # Generic trap phrases and Egyptian corporate suffixes must not match addresses.
    for trap in (
        "اشتغلت في شارع تجاري كبير لمدة سنتين.",
        "اتنقلت لحي تاني قريب من الشغل.",
        "برج المراقبة في الموقع بيشتغل ٢٤ ساعة، ده قانوني؟",
        "شركة النور ش.م.م",
        "تأسست شركة الأمل ش.م.م، القاهرة",
        "شركة الأفق ش.م.م.",
        "شركة النيل ش.ذ.م.م",
    ):
        assert detector.detect(trap) == [], trap


def test_scrum_481_person_names_and_traps() -> None:
    detector = RuleBasedDetector()
    cases = [
        ("أنا محمود سعيد عبد الله وشغال في مصنع", ["محمود سعيد عبد الله"]),
        ("انا محمود سعيد وشغال", ["محمود سعيد"]),
        ("أنا هالة إبراهيم منصور، موظفة", ["هالة إبراهيم منصور"]),
        ("اسمي كريم عادل فوزي، ورقمي القومي", ["كريم عادل فوزي"]),
        ("اسمي باسم علي، محتاج استشارة", ["باسم علي"]),
        ("الفاتورة باسم باسم علي", ["باسم علي"]),
        ("ضد باسم علي", ["باسم علي"]),
        ("أخي باسم حضر الجلسة", ["باسم"]),
        ("اسمي على حسن", ["على حسن"]),
        ("الموكل على محمود", ["على محمود"]),
        ("أنا محمود على سعيد", ["محمود على سعيد"]),
        ("السيد محمد على حسن", ["محمد على حسن"]),
        ("الموكل سامح رمضان على يطالب بأجره", ["سامح رمضان على"]),
        ("اسمى محمود سعيد", ["محمود سعيد"]),
        ("أختى منى", ["منى"]),
        ("بأسمي أحمد علي", ["أحمد علي"]),
        ("والموكل أحمد علي حضر", ["أحمد علي"]),
        ("والأستاذ طارق سليمان", ["طارق سليمان"]),
        ("وضد حسام عبد الرحمن", ["حسام عبد الرحمن"]),
        ("وأصيب العامل مصطفى جمال", ["مصطفى جمال"]),
        ("ذهبت عند الحاجة فاطمة الزهراء", ["فاطمة الزهراء"]),
        ("اسمي هبة الله محمد علي", ["هبة الله محمد علي"]),
        ("اسمي منة الله حسن", ["منة الله حسن"]),
        ("الموكل سعد الله أحمد", ["سعد الله أحمد"]),
        ("أنا أحمد محمد سعيد عبد الله", ["أحمد محمد سعيد عبد الله"]),
        ("الموكل سامح رمضان علي يطالب بأجره", ["سامح رمضان علي"]),
        ("Hi, my name is Youssef Nabil and my manager refuses", ["Youssef Nabil"]),
        ("أصيب العامل مصطفى جمال أثناء قيادة", ["مصطفى جمال"]),
        ("أختي منى اشتغلت عند ست", ["منى"]),
        (
            "حضر الأستاذ طارق سليمان المحامي عن المدعي ياسر فتحي إسماعيل وقدم",
            ["طارق سليمان", "ياسر فتحي إسماعيل"],
        ),
        ("الفاتورة باسم رانيا محمد شوقي وعنواني", ["رانيا محمد شوقي"]),
        ("إداري الدقي ضد حسام عبد الرحمن.", ["حسام عبد الرحمن"]),
        (
            "الشاهد محمد عيد يقرر أن الموكلة سلوى حامد كانت تعمل",
            ["محمد عيد", "سلوى حامد"],
        ),
        ("معاك إسلام، عايز أعرف", ["إسلام"]),
        ("والمحامي القديم كان فريد الشناوي.", ["فريد الشناوي"]),
        (
            "أنا إيمان عبد العزيز، ومديري حازم رشدي بيضايقني",
            ["إيمان عبد العزيز", "حازم رشدي"],
        ),
        ("اسمي نادية حسن وإيميلي", ["نادية حسن"]),
        ("طعن المدعي جمال حسني على الحكم", ["جمال حسني"]),
        ("واسمي شيماء.", ["شيماء"]),
        ("صاحب الشغل الحاج سيد عبد الفتاح مش راضي", ["سيد عبد الفتاح"]),
        ("حضرت السيدة فاطمة الزهراء محمود وقررت", ["فاطمة الزهراء محمود"]),
        ("د. خالد حسن حضر المعاينة", ["خالد حسن"]),
        ("المهندسة ريم طارق أرسلت التقرير", ["ريم طارق"]),
    ]
    for text, expected in cases:
        got = [
            s.text for s in detector.detect(text) if s.entity_type is EntityType.PERSON
        ]
        assert got == expected, text

    for trap in (
        "السيد الوزير المختص يصدر قراراً بتحديد الأعمال الخطرة.",
        "المتهم الأول والمتهم الثاني حضرا الجلسة.",
        "المحامي العام أحال القضية إلى النيابة.",
        "أنا ساكن في المنطقة العاشرة، مدينة نصر.",
        "ودلوقتي بيقول أنا بريء الذمة، هل موقفه سليم؟",
        "لو مديري نزلني شغل في يوم إجازة رسمية",
        "مديري شغلنا سبعة أيام متصلة",
        "كلما دعت الحاجة لذلك",
        "القوى العاملة والهجرة",
        "ويسدد المتهم راغب التصالح بعد رفع الدعوى",
        "باسم القانون تصدر الأحكام",
        "ضد عيوب الصناعة",
        "دعوى ضد الشركة",
        "طعن ضد قرار الفصل",
        "شكوى ضد صاحب العمل",
        "باسم باسم باسم",
        "أ. يجوز للعامل الحصول على إجازة",
        "أ. في حالة الفصل التعسفي",
        "د. عدم الالتزام بالميعاد",
        "بند د. لا يجوز الخصم",
        "السيد في مصر يتمتع بحق",
        "الأستاذ لا يرد على الهاتف",
        "م. تسري أحكام هذا القانون",
        "م. تلتزم الشركة بأداء الأجر",
        "م. تنص على جواز الفصل",
        "عند الحاجة لتوقيع العقد",
        "عند الحاجة يمكن تأجيل الجلسة",
        "السيد ــــــــ",
    ):
        persons = [
            s for s in detector.detect(trap) if s.entity_type is EntityType.PERSON
        ]
        assert persons == [], (trap, persons)


def test_scrum_481_zero_false_positives_on_corpus_and_questions() -> None:
    import pathlib

    detector = RuleBasedDetector()
    data_dir = pathlib.Path(__file__).resolve().parents[1] / "data"
    corpus_files = (
        data_dir / "labor_law.jsonl",
        data_dir / "laws" / "labor-14-2025.jsonl",
        data_dir / "laws" / "consumer-181-2018.jsonl",
        data_dir / "laws" / "personal-data-151-2020.jsonl",
        data_dir / "questions.jsonl",
    )
    hits: list[tuple[str, int, str, str]] = []
    for path in corpus_files:
        for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            row = json.loads(line)
            text = row.get("text") or row.get("question") or ""
            for s in detector.detect(text):
                hits.append((path.name, idx, s.entity_type.value, s.text))
    assert hits == []


def test_scrum_481_redaction_eval_metrics_and_no_canaries() -> None:
    import pathlib

    from scripts.eval_redaction import evaluate, load_set

    detector = RuleBasedDetector()
    eval_path = (
        pathlib.Path(__file__).resolve().parents[1]
        / "data"
        / "eval"
        / "redaction_test_set.jsonl"
    )
    report = evaluate(load_set(eval_path), detector)
    assert report["per_type"]["person"]["fully_hidden"] == 24
    assert report["per_type"]["address"]["fully_hidden"] == 8
    assert report["per_type"]["phone"]["fully_hidden"] == 11
    assert report["per_type"]["car_plate"]["fully_hidden"] == 4
    assert report["per_type"]["national_id"]["fully_hidden"] == 5
    assert report["over_redaction_rate"] == 0.0
    assert report["false_positive_spans"] == []
    assert report["type_mixups"] == 0

    # End-to-end check that raw canary values never appear in redacted outbound text.
    flt = build_default_outbound_filter(store=InMemoryPlaceholderStore())
    canaries = (
        "محمود سعيد عبد الله",
        "02 2345 6789",
        "أ ب ج 1234",
        "١٤ شارع النصر، المعادي، القاهرة",
    )
    prompt = (
        f"أنا {canaries[0]}، تليفوني الأرضي {canaries[1]}، "
        f"عربيتي {canaries[2]}، وساكن في {canaries[3]}."
    )
    with redaction_scope("conversation", uuid.uuid4()):
        call = flt.prepare([LLMMessage.user(prompt)])
    outbound_text = call.messages[0].content
    for raw in canaries:
        assert raw not in outbound_text
    assert outbound_text == (
        "أنا [شخص_1]، تليفوني الأرضي [هاتف_1]، "
        "عربيتي [لوحة_سيارة_1]، وساكن في [عنوان_1]."
    )
    assert call.restore(outbound_text) == prompt


def test_scrum_481_hostile_inputs_stay_linear_time() -> None:
    import time

    detector = RuleBasedDetector()
    payloads = (
        "شارع " + " " * 40000,
        "شارع أ، " + "الدور " * 5000,
        "02" + " 1" * 20000,
        "0" * 40000,
        "أ " * 20000 + "1234",
        "أ" + "\u200b" * 20000 + "ب 1234",
        "الموكل " * 6000,
        "الموكل أحمد سعيد " * 3000,
        "أنا " * 10000,
        "انا " * 10000,
        "باسم " * 8000,
        "عن طريق " * 5000,
        "15 شارع " + "ا" * 40000,
        "شارع النصر" + "، الدور 1" * 4000,
        "ش 12 02 12345678 " * 4000,
        "01012345678 " * 4000 + "شارع النصر " * 4000,
        "سيارة أبج 1234 " * 4000,
    )
    for payload in payloads:
        t0 = time.perf_counter()
        detector.detect(payload)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert elapsed_ms < 2000, (len(payload), elapsed_ms)


def test_pr602_round2_manal_and_noura_regressions() -> None:
    """PR #602 Round 2: all 8 Manal blocking cases + all Noura inline threads."""
    detector = RuleBasedDetector()

    def _new_filter():
        return (
            build_default_outbound_filter(store=InMemoryPlaceholderStore()),
            uuid.uuid4(),
        )

    # Manal's 7 colloquial no-redaction questions must stay completely unchanged.
    for clean_q in (
        "أخي اتفصل من الشغل من غير إنذار",
        "مديري بيخصم من مرتبي كل شهر",
        "معاك حق ولا لأ في الموضوع ده؟",
        "الحاج اللي مأجرلي الشقة عايز يطردني",
        "ساكن في شارع رئيسي والإيجار زاد",
        "my name is not on the contract",
        "أنا مسيحي وعايز إجازة العيد",
    ):
        assert detector.detect(clean_q) == [], (clean_q, detector.detect(clean_q))

    # Manal's run-on name + all 7 PII samples.
    assert [
        s.text
        for s in detector.detect("أنا سارة منصور ومحتاجة استشارة")
        if s.entity_type is EntityType.PERSON
    ] == ["سارة منصور"]
    for text, etype, expected in (
        ("أنا سارة منصور", EntityType.PERSON, "سارة منصور"),
        ("اسمي كريم عادل", EntityType.PERSON, "كريم عادل"),
        ("my name is Youssef Nabil", EntityType.PERSON, "Youssef Nabil"),
        (
            "12 شارع التحرير، الدقي، الجيزة",
            EntityType.ADDRESS,
            "12 شارع التحرير، الدقي، الجيزة",
        ),
        ("02 2345 6789", EntityType.PHONE, "02 2345 6789"),
        ("أ ب ج 1234", EntityType.CAR_PLATE, "أ ب ج 1234"),
        ("أختي منى فتحي", EntityType.PERSON, "منى فتحي"),
    ):
        hits = [(s.entity_type, s.text) for s in detector.detect(text)]
        assert (etype, expected) in hits, (text, hits)

    # Thread #1: newlines after labels and street keywords.
    for text, etype, expected in (
        ("المدعي:\nأحمد محمود علي", EntityType.PERSON, "أحمد محمود علي"),
        ("اسم الموكل:\nأحمد محمود", EntityType.PERSON, "أحمد محمود"),
        ("السيد/\nأحمد محمود", EntityType.PERSON, "أحمد محمود"),
        ("شارع\nالنصر", EntityType.ADDRESS, "شارع\nالنصر"),
    ):
        hits = [(s.entity_type, s.text) for s in detector.detect(text)]
        assert (etype, expected) in hits, (text, hits)

    # Thread #2: mobile followed by ":digit" still redacts.
    assert [
        s.text
        for s in detector.detect("كلمني على 01012345678:10 صباحا")
        if s.entity_type is EntityType.PHONE
    ] == ["01012345678"]
    assert [
        s.text
        for s in detector.detect("01012345678:01112345678")
        if s.entity_type is EntityType.PHONE
    ] == ["01012345678", "01112345678"]

    # Thread #3: honorific + official title keeps the name; bare titles stay [].
    for text, expected in (
        ("السيد المستشار أحمد محمود", ["أحمد محمود"]),
        ("السيد القاضي أحمد محمود", ["أحمد محمود"]),
        ("السيد الوزير يقرر", []),
        ("السيد المحامي العام", []),
    ):
        assert [
            s.text for s in detector.detect(text) if s.entity_type is EntityType.PERSON
        ] == expected, text

    # Thread #4: راغب, مصري, حكم stay real names; legal idiom stays [].
    for text, expected in (
        ("الأستاذ راغب السيد", ["راغب السيد"]),
        ("المدعي أحمد راغب حسن", ["أحمد راغب حسن"]),
        ("السيد أحمد مصري علي", ["أحمد مصري علي"]),
        ("الأستاذ حكم محمود", ["حكم محمود"]),
        ("ويسدد المتهم راغب التصالح بعد رفع الدعوى", []),
    ):
        assert [
            s.text for s in detector.detect(text) if s.entity_type is EntityType.PERSON
        ] == expected, text

    # Thread #5: preposition على stops name capture so Turn-2 matches.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        t1 = flt.prepare([LLMMessage.user("السيد أحمد محمود على علم بالقرار")])
        assert t1.messages[0].content == "السيد [شخص_1] على علم بالقرار"
        t2 = flt.prepare([LLMMessage.user("أحمد محمود عايز استشارة")])
        assert t2.messages[0].content == "[شخص_1] عايز استشارة"
    assert [
        s.text
        for s in detector.detect("المدعي أحمد محمود على خلاف مع الشركة")
        if s.entity_type is EntityType.PERSON
    ] == ["أحمد محمود"]
    assert [
        s.text
        for s in detector.detect("السيد أحمد على حسن")
        if s.entity_type is EntityType.PERSON
    ] == ["أحمد على حسن"]

    # Thread #6: self-intro stops at و-prefixed clause; Turn-2 matches.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        t1 = flt.prepare([LLMMessage.user("أنا أحمد وعندي مشكلة")])
        assert t1.messages[0].content == "أنا [شخص_1] وعندي مشكلة"
        t2 = flt.prepare([LLMMessage.user("أحمد عايز يستقيل")])
        assert t2.messages[0].content == "[شخص_1] عايز يستقيل"
    assert [
        s.text
        for s in detector.detect("اسمي محمود وعمري 30 سنة")
        if s.entity_type is EntityType.PERSON
    ] == ["محمود"]

    # Thread #8: bare colloquial triggers don't store ordinary words.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        for txt in (
            "معاك حق في كلامك",
            "سبب رئيسي للفصل",
            "مديري طردني من الشغل",
        ):
            assert flt.prepare([LLMMessage.user(txt)]).messages[0].content == txt
        assert (
            flt.prepare([LLMMessage.user("هل ليا حق في التعويض؟")]).messages[0].content
            == "هل ليا حق في التعويض؟"
        )

    # Thread #9: common أنا sentences stay intact.
    for txt in (
        "أنا مطلقة ومعي طفلين",
        "أنا لسه مستلمتش مرتبي",
        "أنا اشتريت موبايل",
        "أنا مسيحي وعايز إجازة العيد",
        "أنا سعيد جدا",
    ):
        assert detector.detect(txt) == [], (txt, detector.detect(txt))

    # Thread #10: legal references and car brands/years aren't plates.
    for txt in (
        "مادة أ ب 123",
        "البند أ و ب 2025",
        "سيارة كيا 2020",
        "السيارة منذ 2019",
    ):
        assert [
            s for s in detector.detect(txt) if s.entity_type is EntityType.CAR_PLATE
        ] == [], txt

    # Thread #11: ordinary المنطقة usages stay intact.
    for txt in (
        "المنطقة التي أعمل بها",
        "المنطقة كلها ضلمة",
        "هل المنطقة دي آمنة",
    ):
        assert detector.detect(txt) == [], (txt, detector.detect(txt))

    # Thread #13: joined/cued plate forms redact.
    for txt, expected in (
        ("السيارة رقم أبج 1234", ["أبج 1234"]),
        ("رقم اللوحة: أبج 1234", ["أبج 1234"]),
        ("عربيتي أبج1234", ["أبج1234"]),
    ):
        assert [
            s.text
            for s in detector.detect(txt)
            if s.entity_type is EntityType.CAR_PLATE
        ] == expected, txt

    # Thread #14: الحي / عزبة / مساكن continuations + 1-segment lookahead.
    for txt, expected in (
        (
            "عنواني 14 شارع النصر، الحي السابع، مدينة نصر",
            "14 شارع النصر، الحي السابع، مدينة نصر",
        ),
        (
            "عنواني 14 شارع النصر، عزبة النخل، القاهرة",
            "14 شارع النصر، عزبة النخل، القاهرة",
        ),
        (
            "14 شارع النصر، مساكن النزهة الجديدة، القاهرة",
            "14 شارع النصر، مساكن النزهة الجديدة، القاهرة",
        ),
    ):
        assert [
            s.text for s in detector.detect(txt) if s.entity_type is EntityType.ADDRESS
        ] == [expected], txt

    # Thread #15: +20 (2) and 20 2 landlines redact; years + digits stay [].
    for phone in ("+20 (2) 23456789", "20 2 23456789"):
        assert [(s.entity_type, s.text) for s in detector.detect(phone)] == [
            (EntityType.PHONE, phone)
        ], phone
    assert detector.detect("2025 12345678") == []

    # Round 3 ReDoS #2: _CAR_PLATE_CUE_RE stays linear on long spaces.
    import time

    for payload in (
        "سيارة" + " " * 4000 + "!",
        "سيارة" + " " * 4000 + "رقم" + " " * 4000 + "!",
    ):
        t0 = time.perf_counter()
        detector.detect(payload)
        assert (time.perf_counter() - t0) * 1000 < 200

    # Round 3: Egyptian/Coptic/compound/Latin names redact cleanly.
    for text, expected in (
        ("أنا عبدالرحمن علي", ["عبدالرحمن علي"]),
        ("أنا عبدالله حسن", ["عبدالله حسن"]),
        ("أنا إيهاب محمود", ["إيهاب محمود"]),
        ("أنا مؤمن سعيد", ["مؤمن سعيد"]),
        ("أنا بيشوي جورج", ["بيشوي جورج"]),
        ("أنا كيرلس جرجس", ["كيرلس جرجس"]),
        ("أنا John Smith", ["John Smith"]),
        ("معاك كيرلس جورج", ["كيرلس جورج"]),
        ("معاك عبدالرحمن علي", ["عبدالرحمن علي"]),
        ("السيد المستشار إيهاب فؤاد", ["إيهاب فؤاد"]),
        ("السيد المستشار كيرلس جورج", ["كيرلس جورج"]),
        ("أخي بيومي فؤاد", ["بيومي فؤاد"]),
        ("أخي حسني مبارك", ["حسني مبارك"]),
        ("الحاج متولي سعيد", ["متولي سعيد"]),
        ("الحاج مالك علي", ["مالك علي"]),
        ("رئيسي طارق سليمان بيضايقني", ["طارق سليمان"]),
        ("باسم مصري علي", ["مصري علي"]),
        ("ضد راغب محمد", ["راغب محمد"]),
        ("الموكل محمود حسن على شحاتة", ["محمود حسن على شحاتة"]),
        ("أنا أحمد سعيد على متولي", ["أحمد سعيد على متولي"]),
    ):
        assert [
            s.text for s in detector.detect(text) if s.entity_type is EntityType.PERSON
        ] == expected, text

    # Round 3: after_role legal/nationality guards + colloquial verbs/states.
    for txt in (
        "المدعي حكم عليه بالغرامة",
        "الموكل حكم محكمة النقض",
        "المحامي حكم بالبراءة",
        "الشاهد مصري الجنسية",
        "المدعي مصري مقيم بالخارج",
        "الموكل راغب محكمة",
        "باسم حكم",
        "أختي عندها مشكلة في الشغل",
        "زوجي ساب البيت وسافر",
        "أخي فتح مشروع جديد",
        "زوجتي خدت إجازة وضع",
        "الحاجة تعبانة في المستشفى",
    ):
        assert [
            s for s in detector.detect(txt) if s.entity_type is EntityType.PERSON
        ] == [], (txt, detector.detect(txt))

    assert [
        s
        for s in detector.detect("الحاج عنده عمارة في الدقي")
        if s.entity_type is EntityType.PERSON
    ] == []
    assert [
        s
        for s in detector.detect("سيارة جاك 2022")
        if s.entity_type is EntityType.CAR_PLATE
    ] == []
    assert [
        s for s in detector.detect("20/3/2025 103") if s.entity_type is EntityType.PHONE
    ] == []
    assert [
        s.text
        for s in detector.detect("المنطقة الصناعية الثالثة، مدينة بدر")
        if s.entity_type is EntityType.ADDRESS
    ] == ["المنطقة الصناعية الثالثة، مدينة بدر"]
    assert detector.detect("المنطقة الصناعية") == []
    assert [
        s.text
        for s in detector.detect("عنواني 14 شارع النصر، ومش عارف، القاهرة")
        if s.entity_type is EntityType.ADDRESS
    ] == ["14 شارع النصر"]


def test_pr602_round3_esraa_manal_and_noura_threads() -> None:
    """PR #602 Round 3: Esraa (3+3), Manal (2), and Noura (#16-#33)."""
    import time

    detector = RuleBasedDetector()

    def _new_filter():
        return (
            build_default_outbound_filter(store=InMemoryPlaceholderStore()),
            uuid.uuid4(),
        )

    # Manal Round 2 + Esraa #1/#3 & follow-ups + Noura #21/#22/#23: no redaction.
    for clean in (
        "الأستاذ قالي ارفع قضية",
        "اسمي اتكتب غلط في العقد",
        "الدكتور كتب تقرير طبي",
        "شركة النور ش.م.م. القاهرة",
        "ولا باسم مستعار الحق المتنازع فيه كله",
        "باسم مدينه",
        "التأمين ضد إصابات العمل",
        "قضية ضد رب العمل",
        "قدم العامل استقالته كتابة",
        "زوجي طلقني غيابي من شهر",
        "مديري نقلني لفرع تاني",
        "والدي كتب الشقة باسم أخويا",
        "لو اختلفنا على مواصفات الحاجة أثبت إزاي؟",
        "يعاقب المتهم بالحبس مدة",
        "أقوال الشاهد بعد",
        "أنا مالك الشقة والمستأجر رافض يدفع",
        "أنا أم لطفلين وبشتغل 8 ساعات",
        "السعر 1200.50 1500",
        "من 10/2024 2025",
        "البنود أ ب ج 2025",
        "المواد أ ب 123",
        "بند 3 أ ب 100",
        "سيارة بنز 2020",
        "ب و174",
    ):
        assert detector.detect(clean) == [], (clean, detector.detect(clean))

    # Esraa #2 & follow-up + Noura #16/#17/#19/#20/#30: person detections.
    for txt, exp in (
        ("موكلي السيد/ أحمد محمد علي اتفصل من الشغل", ["أحمد محمد علي"]),
        ("صاحب الشغل اسمه حسام فاروق", ["حسام فاروق"]),
        ("السيدة عايشة محمد حسن حضرت", ["عايشة محمد حسن"]),
        ("الأستاذ أحمد وعلي حضروا", ["أحمد", "علي"]),
        ("أنا سارة وعلى فكرة الموضوع مهم", ["سارة"]),
        ("الأستاذ أحمد وعلي مدار السنة", ["أحمد"]),
        ("الأستاذ أحمد ومالك الشقة حضروا", ["أحمد"]),
        ("أنا أحمد وأم لطفلين", ["أحمد"]),
        ("الموكل أحمد وراغب في الصلح", ["أحمد"]),
        ("السيدة سارة ونور الشمس", ["سارة"]),
        ("السيد مسلم أحمد", ["مسلم أحمد"]),
        ("اسمي عايشة محمد", ["عايشة محمد"]),
        ("السيد محمد والي", ["محمد والي"]),
        ("السيد حسن ورداني", ["حسن ورداني"]),
        ("الأستاذ\nأحمد علي", ["أحمد علي"]),
        ("اسمي أحمد اتخصم مني يومين", ["أحمد"]),
        ("أخي محمد ضربه صاحب الشغل", ["محمد"]),
        ("السيد مُحمد علي", ["مُحمد علي"]),
        ("السيد أحمَد علي", ["أحمَد علي"]),
    ):
        got = [
            s.text for s in detector.detect(txt) if s.entity_type is EntityType.PERSON
        ]
        assert got == exp, (txt, got)

    # #20 Turn-2 continuity after stripping verb.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        c1 = flt.prepare([LLMMessage.user("اسمي أحمد اتخصم مني يومين")])
        assert c1.messages[0].content == "اسمي [شخص_1] اتخصم مني يومين"
        c2 = flt.prepare([LLMMessage.user("أحمد عايز تعويض")])
        assert c2.messages[0].content == "[شخص_1] عايز تعويض"

    # #28: name directly before an address is trimmed, never dropped.
    for txt, exp_p in (
        ("أنا أحمد علي شارع النصر، المعادي، القاهرة", "أحمد علي"),
        ("الموكل أحمد علي عمارة 7 شارع النصر، المعادي، القاهرة", "أحمد علي"),
    ):
        flt, sid = _new_filter()
        with redaction_scope("conversation", sid):
            out = flt.prepare([LLMMessage.user(txt)]).messages[0].content
            assert exp_p not in out, (txt, out)
            assert "[شخص_1]" in out and "[عنوان_1]" in out, (txt, out)

    # #19 & #32: Unicode space, newline, and spaced dashes in phones.
    for phone in (
        "010\n12345678",
        "010\u202f12345678",
        "010 - 12345678",
        "040 - 3312345",
        "02 – 23456789",
    ):
        got = [(s.entity_type, s.text) for s in detector.detect(phone)]
        assert got == [(EntityType.PHONE, phone)], (phone, got)

    # #25: stored 2-letter plate doesn't mask joined common Arabic words.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("عربيتي م ن 500")])
        assert (
            flt.prepare([LLMMessage.user("دفعت من 500 جنيه لحد 900")])
            .messages[0]
            .content
            == "دفعت من 500 جنيه لحد 900"
        )
        assert (
            "[لوحة_سيارة_1]"
            in flt.prepare([LLMMessage.user("م ن 500")]).messages[0].content
        )
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("عربيتي ف ي 2025")])
        assert (
            flt.prepare([LLMMessage.user("اتفصلت في 2025 من الشغل")])
            .messages[0]
            .content
            == "اتفصلت في 2025 من الشغل"
        )

    # #29: digits-first car plates detect and normalize with letters-first.
    for txt, exp in (
        ("عربيتي 1234 أ ب ج", "1234 أ ب ج"),
        ("رقم السيارة 1234 أبج", "1234 أبج"),
    ):
        got = [
            s.text
            for s in detector.detect(txt)
            if s.entity_type is EntityType.CAR_PLATE
        ]
        assert got == [exp], (txt, got)
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        c1 = flt.prepare([LLMMessage.user("عربيتي أ ب ج 1234")])
        c2 = flt.prepare([LLMMessage.user("رقم السيارة 1234 أبج")])
        assert "[لوحة_سيارة_1]" in c1.messages[0].content
        assert "[لوحة_سيارة_1]" in c2.messages[0].content

    # #18, #24, #31, #33: address continuation, facility stops, longest place,
    # building letter/slash numbers.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        out = (
            flt.prepare(
                [LLMMessage.user("14 شارع النصر 01012345678 الدور الخامس شقة 5")]
            )
            .messages[0]
            .content
        )
        assert "الدور الخامس" not in out and "شقة 5" not in out, out
        assert "01012345678" not in out, out

    for txt, exp_addr in (
        ("ساكن في شارع النصر، مكتب العمل رفض الشكوى بتاعتي", ["شارع النصر"]),
        ("ساكن في شارع النصر، قسم الشرطة رفض يعمل محضر", ["شارع النصر"]),
        ("ساكن في 14 شارع النصر، المعادي ومحتاج مساعدة", ["14 شارع النصر، المعادي"]),
        ("14 شارع النصر، المعادي الجديدة", ["14 شارع النصر، المعادي الجديدة"]),
        ("14أ شارع النصر", ["14أ شارع النصر"]),
        ("14 ب شارع النصر", ["14 ب شارع النصر"]),
        ("١٤/٣ شارع النصر", ["١٤/٣ شارع النصر"]),
    ):
        got = [
            s.text for s in detector.detect(txt) if s.entity_type is EntityType.ADDRESS
        ]
        assert got == exp_addr, (txt, got)

    # 40k-char ReDoS stress guard (linear O(n), no catastrophic backtracking).
    for hostile in (
        "010" + " " * 40000 + "12345678",
        "010" + "-" * 40000 + "12345678",
        "الأستاذ " + "أ" * 40000,
        "عربيتي أ" + "\u200b" * 40000 + "ب",
    ):
        t0 = time.perf_counter()
        detector.detect(hostile)
        assert (time.perf_counter() - t0) * 1000 < 250


def test_pr602_round35_review_and_security_regressions() -> None:
    """PR #602 Round-3.5: address every finding from preflight and security gates."""
    import time

    detector = RuleBasedDetector()

    def _new_filter():
        return (
            build_default_outbound_filter(store=InMemoryPlaceholderStore()),
            uuid.uuid4(),
        )

    # 1. Cued 2-letter + 3-digit plates (incl. ZWC, نقل) detect; uncued stay clean.
    for txt, exp_pl in (
        ("عربيتي ق س123", ["ق س123"]),
        ("نمرة سيارتي أ ب345", ["أ ب345"]),
        ("سيارة نقل ط م567", ["ط م567"]),
        ("عربيتي ب\u200bو174", ["ب\u200bو174"]),
        ("لوحة السيارة س د\u200b123", ["س د\u200b123"]),
        ("عربيتي ب و174", ["ب و174"]),
    ):
        got = [
            s.text
            for s in detector.detect(txt)
            if s.entity_type is EntityType.CAR_PLATE
        ]
        assert got == exp_pl, (txt, got)
    assert detector.detect("ب و174") == []

    # 2. ZWC (9+), U+2060, shadda, tatweel, ومن reuse, and 2/3-letter prose.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        c1 = flt.prepare([LLMMessage.user("عربيتي م ن 500")]).messages[0].content
        assert "[لوحة_سيارة_1]" in c1
        for evasive in (
            "عربيتي م ن" + "\u200b" * 9 + "500",
            "عربيتي م\u2060ن 500",
            "بعت من\u200b 500",
            "من\u200b500",
            "رقمها من 500",
            "لوحتها من 500",
            "عربيتي القديمة من 500",
            "عربيتي، من 500",
            "سيارتي الحمراء من 500 اتسرقت",
            "من 500 هي نمرة عربيتي",
            "عربيتي القديمة 500 من",
            "عربيتي ومن 500",
        ):
            out = flt.prepare([LLMMessage.user(evasive)]).messages[0].content
            assert "[لوحة_سيارة_1]" in out and "[لوحة_سيارة_2]" not in out, (
                evasive,
                out,
            )
        for prose in (
            "دفعت مـن 500 جنيه",
            "بعت العربية من 500 جنيه",
            "دفعت من 500 جنيه لحد 900",
        ):
            assert flt.prepare([LLMMessage.user(prose)]).messages[0].content == prose

    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("عربيتي 1234 أ ب ج")])
        out = (
            flt.prepare([LLMMessage.user("1234" + "\u200b" * 9 + "ابج")])
            .messages[0]
            .content
        )
        assert out == "[لوحة_سيارة_1]", out
        shadda_out = (
            flt.prepare([LLMMessage.user("عربيتي 1234 أبجّ")]).messages[0].content
        )
        assert shadda_out == "عربيتي [لوحة_سيارة_1]", shadda_out

    for t1_plate, prose in (
        ("عربيتي ف ي 2025", "اتباعت العربية في 2025"),
        ("عربيتي ف ي 2025", "اتفصلت في 2025 من الشغل"),
        ("عربيتي ع ل ي 500", "دفعت على 500 جنيه"),
        ("عربيتي و م ن 500", "دفعت ومن 500 جنيه"),
        ("عربيتي ر ب 500", "دفعت رب 500 جنيه"),
    ):
        flt, sid = _new_filter()
        with redaction_scope("conversation", sid):
            flt.prepare([LLMMessage.user(t1_plate)])
            assert flt.prepare([LLMMessage.user(prose)]).messages[0].content == prose

    # 3. Unlisted names, prefix exemptions, surnames, أ.د., vs ج.م.
    for txt, exp_p in (
        ("أختي نيفين كامل اتفصلت", ["نيفين كامل"]),
        ("دعوى ضد شنودة كامل", ["شنودة كامل"]),
        ("عقد باسم نيفين محمود", ["نيفين محمود"]),
        ("أصيب العامل شنودة كامل في المصنع", ["شنودة كامل"]),
        ("الحاج زغلول", ["زغلول"]),
        ("الحاج عبدو", ["عبدو"]),
        ("الموكل والي محمد حضر", ["والي محمد"]),
        ("المحامي فاليري جورج", ["فاليري جورج"]),
        ("الموكل بالي حسن", ["بالي حسن"]),
        ("السيد أحمد بيرم", ["أحمد بيرم"]),
        ("السيد محمد بيبرس", ["محمد بيبرس"]),
        ("السيد أحمد طلب تعويض", ["أحمد"]),
        ("السيد محمد فتح", ["محمد فتح"]),
        ("مديري John Smith", ["John Smith"]),
        ("الأستاذة أ.د. سارة علي", ["سارة علي"]),
        ("أنا سارة منصور ومحتاجة استشارة", ["سارة منصور"]),
        ("أنا أحمد علي وعاوزة استشارة", ["أحمد علي"]),
        ("أنا أحمد علي واطردت من الشغل", ["أحمد علي"]),
        ("أنا أحمد علي ومفيش حل", ["أحمد علي"]),
        ("أنا أحمد علي وجوزي ضربني", ["أحمد علي"]),
        ("أنا أحمد علي ومراتي رافعة قضية", ["أحمد علي"]),
        ("أنا أحمد علي وسوف أرفع دعوى", ["أحمد علي"]),
        ("السيد محمد وكيل النيابة", ["محمد"]),
        ("السيد محمد عَلَى الحساب", ["محمد"]),
        ("حضر الموظف راضي الجلسة", ["راضي"]),
        ("أنا عايشة محمد", ["عايشة محمد"]),
        ("أنا مسلم أحمد", ["مسلم أحمد"]),
        ("السيدة عايشة محمد حسن حضرت", ["عايشة محمد حسن"]),
        ("الأستاذ أحمد وعلي حضروا", ["أحمد", "علي"]),
        ("أنا سارة وعلى فكرة الموضوع مهم", ["سارة"]),
        ("الأستاذ أحمد وعلي مدار السنة", ["أحمد"]),
        ("الأستاذ أحمد ومالك الشقة حضروا", ["أحمد"]),
        ("أنا أحمد وأم لطفلين", ["أحمد"]),
        ("الموكل أحمد وراغب في الصلح", ["أحمد"]),
        ("السيدة سارة ونور الشمس", ["سارة"]),
        ("السيد مسلم أحمد", ["مسلم أحمد"]),
        ("اسمي عايشة محمد", ["عايشة محمد"]),
    ):
        got = [
            s.text for s in detector.detect(txt) if s.entity_type is EntityType.PERSON
        ]
        assert got == exp_p, (txt, got)

    assert detector.detect("بمبلغ 500 ج.م. أحمد علي") == []

    # 4. Ambiguous names & adjective-ambiguous intros.
    for clean in (
        "الشاهد مسلم المفتاح للمالك",
        "السيد عايشة في المحكمة",
        "الأستاذ مسلم في المسجد",
        "أنا مالك عقار ومش عارف أعمل إيه",
        "أنا أم طفلين ومطلقة",
        "أنا أم عزباء وعندي مشكلة",
    ):
        assert [
            s.text for s in detector.detect(clean) if s.entity_type is EntityType.PERSON
        ] == [], (clean, detector.detect(clean))

    # 5. Multi-person و-conjunction chaining & Turn-2 continuity.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        c1 = (
            flt.prepare([LLMMessage.user("الأستاذ أحمد ومحمود حضروا")])
            .messages[0]
            .content
        )
        assert "أحمد" not in c1 and "محمود" not in c1, c1
        assert "[شخص_1]" in c1 and "[شخص_2]" in c1, c1
        c2 = flt.prepare([LLMMessage.user("محمود رفض التوقيع")]).messages[0].content
        assert c2 == "[شخص_2] رفض التوقيع", c2

    # 6. Multi-phone, trailing-email, and stop-verb address continuations.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        out = (
            flt.prepare(
                [
                    LLMMessage.user(
                        "14 شارع النصر 01012345678 الدور الخامس 01122334455 شقة 5"
                    )
                ]
            )
            .messages[0]
            .content
        )
        assert "[هاتف_1]" in out and "[هاتف_2]" in out, out
        assert "الدور الخامس" not in out and "شقة 5" not in out, out
        t2 = flt.prepare([LLMMessage.user("رقمه 01122334455")]).messages[0].content
        assert t2 == "رقمه [هاتف_2]", t2

    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        out = (
            flt.prepare(
                [LLMMessage.user("14 شارع النصر 01012345678 الدور الخامس a@b.com")]
            )
            .messages[0]
            .content
        )
        assert "[بريد_1]" in out and "@b.com" not in out, out
        assert "الدور الخامس" not in out, out

    stop_addrs = [
        s.text
        for s in detector.detect(
            "14 شارع النصر 01012345678 الدور الخامس شقة 5 ومحتاج محامي"
        )
        if s.entity_type is EntityType.ADDRESS
    ]
    assert stop_addrs == ["14 شارع النصر", "الدور الخامس شقة 5"], stop_addrs

    # 7. Bare phone false positives vs genuine mobile followed by "ألف".
    for clean in (
        "10 20 30 40 50",
        "من 10 2024 2025",
        "المبلغ 1000000000 جنيه",
        "قيمة العقد 1500000000 جنيه",
        "الرقم الضريبي 1234567890",
        "رقم الفاتورة 1020304050",
        "السعر 1200 1500 20",
        "عربيتي 2020 كيا",
        "سيارتي 2020 بنز",
        "السيارة 2020 نقل",
        "عربيتي 2020 مش مرخصة",
        "عربيتي 2020 هو موديل قديم",
        "عربيتي 2020 هي الأولى",
        "سيارتي 2020 لو فيها خبطة",
        "السيارة 2020 كان فيها حادثة",
        "سيارتي 2020 لم ترخص",
        "بمبلغ 1500 ج م",
        "قانون 1948 ق م",
        "حكم 1234 س ص",
        "دفعت 1000 ق ش",
        "ص ب 1234",
        "البندين أ ب 123",
        "المادتين أ ب ج 2025",
        "بند 3 - 4 أ ب 100",
        "المادة 14 مكرر أ ب 100",
        "البنود 1، 2 أ ب ج 2025",
    ):
        assert detector.detect(clean) == [], (clean, detector.detect(clean))

    assert [
        (s.entity_type, s.text) for s in detector.detect("رقمي 01012345678 ألف شكر")
    ] == [(EntityType.PHONE, "01012345678")]

    # 8. Address facilities, complaint stops, and building-letter suffix narrowing.
    for txt, exp_addr in (
        ("14 شارع النصر، مكتب النور", ["14 شارع النصر، مكتب النور"]),
        ("14 شارع النصر، قسم ثاني", ["14 شارع النصر، قسم ثاني"]),
        ("14 شارع النصر، شقة5 مش عايز", ["14 شارع النصر، شقة5"]),
        ("ساكن في شارع النصر، قسم الشرطة في المعادي قالي ارجع", ["شارع النصر"]),
        ("ساكن في شارع النصر، مكتب العمل في القاهرة قال لي مفيش حل", ["شارع النصر"]),
        ("14 شارع النصر، الدور الخامس ومحتاج استشارة", ["14 شارع النصر، الدور الخامس"]),
        ("14 و شارع النصر", ["شارع النصر"]),
        ("السنة 2024 م شارع النصر", ["شارع النصر"]),
    ):
        got = [
            s.text for s in detector.detect(txt) if s.entity_type is EntityType.ADDRESS
        ]
        assert got == exp_addr, (txt, got)

    # 9. O(N) linearity guard for repeated facility continuations.
    detector.detect("14 شارع النصر، مكتب النور" * 10)
    t0 = time.perf_counter()
    detector.detect("14 شارع النصر، مكتب النور" * 800)
    t1 = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()
    detector.detect("14 شارع النصر، مكتب النور" * 1600)
    t2 = (time.perf_counter() - t0) * 1000
    assert t2 / max(t1, 1.0) < 3.5, (t1, t2)
    assert t2 < 450, t2


def test_scrum_481_pr_602_round4_regressions() -> None:
    """PR #602 Round-4: Noura #34-#52, Manal 4 items, and #563 email."""
    from services.llm.redaction import (
        InMemoryPlaceholderStore,
        PlaceholderFilter,
        redaction_scope,
    )

    detector = RuleBasedDetector()

    def _run_turns(turns: list[str]) -> list[str]:
        flt = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        outs: list[str] = []
        with redaction_scope("conversation", uuid.uuid4()):
            for text in turns:
                call = flt.prepare([LLMMessage.user(text)])
                outs.append(call.messages[0].content)
        return outs

    # Manal #1-#3 & #34, #35, #44: ambiguous first names, weak triggers, possessives.
    for safe_txt in (
        "أنا علي حق ولا لأ ؟",
        "أنا رفعت قضية على الشركة",
        "أنا رفعت دعوى",
        "أنا طلعت من الشغل",
        "زوجي علي",
        "زوجي رفعت عليه قضية نفقة",
        "المحامي بتاعي مش بيرد",
        "مديري حاول يفصلني",
        "زوجتي ولدت امبارح",
        "ضد مصنع النسيج",
        "اسمي موجود في العقد",
        "الحاجة وصلت مكسورة والبائع رفض",  # #45
        "رجعت الحاجة للمحل",  # #45
        "اشتريت الحاجة أونلاين وطلعت مضروبة",  # #45
        "د. شهادة الخبرة",  # #46
        "د. عقد العمل",  # #46
        "أ. عقد العمل",  # #46
        "أنا Software Engineer في شركة",  # #47
        "أنا Sales Manager في شركة",  # #47
    ):
        assert [
            s.text
            for s in detector.detect(safe_txt)
            if s.entity_type is EntityType.PERSON
        ] == [], safe_txt

    # Stored 1-word "علي" never matches preposition "على".
    _t1, t2_ali = _run_turns(
        ["اسمي علي", "يجب على صاحب العمل أن يحصل على موافقة العامل على النقل"]
    )
    assert t2_ali == "يجب على صاحب العمل أن يحصل على موافقة العامل على النقل"

    # Manal #4: "أنا رفعت السيد محاسب" hides "رفعت السيد", keeps "محاسب".
    (t1_ref,) = _run_turns(["أنا رفعت السيد محاسب"])
    assert "رفعت السيد" not in t1_ref
    assert "محاسب" in t1_ref

    # Valid known-first-name triggers still hide people (#45, #46, #51, Manal).
    for txt, exp in (
        ("الحاجة سعاد محمود", ["سعاد محمود"]),
        ("الحاج محمود علي", ["محمود علي"]),
        ("د. أحمد محمود", ["أحمد محمود"]),
        ("أ. محمد سعيد", ["محمد سعيد"]),
        ("م. كريم عادل", ["كريم عادل"]),
        ("السيد بيجاد محمد", ["بيجاد محمد"]),  # #36
        ("الموكل بيبرس أحمد", ["بيبرس أحمد"]),  # #36
        ("المدعي أتيم حسن", ["أتيم حسن"]),  # #36
        ("الموكل محمد مسلم", ["محمد مسلم"]),  # #37
        ("السيد أحمد عايش محمود", ["أحمد عايش محمود"]),  # #37
        ("السيد أحمد عايش في القاهرة", ["أحمد"]),  # #37
        ("السيد أحمد وقاص علي", ["أحمد وقاص علي"]),  # #38
        ("الموكل: أحمد ورشان حسن", ["أحمد ورشان حسن"]),  # #38
        ("السيد الأستاذ أحمد علي", ["أحمد علي"]),  # #51
        ("my name is Youssef Nabil", ["Youssef Nabil"]),
        ("مديري أحمد سمير", ["أحمد سمير"]),
        ("صاحب الشغل اسمه حسام فاروق", ["حسام فاروق"]),
    ):
        assert [
            s.text for s in detector.detect(txt) if s.entity_type is EntityType.PERSON
        ] == exp, txt

    # #51 Turn 2: compound title stores only "أحمد علي".
    t1_51, t2_51 = _run_turns(["السيد الأستاذ أحمد علي", "أحمد علي رفض"])
    assert "[شخص_1]" in t1_51
    assert t2_51 == "[شخص_1] رفض"

    # #39, #43, #50, #52: phones, landlines, ISO dates, article lists, ref numbers.
    for ph_txt, exp in (
        ("رقمي 10 1234 5678", ["10 1234 5678"]),
        ("رقمي 10-1234-5678", ["10-1234-5678"]),
        ("02 2345 6789", ["02 2345 6789"]),
        ("+20 (2) 23456789", ["+20 (2) 23456789"]),
        ("040 - 3312345", ["040 - 3312345"]),
    ):
        assert [
            s.text for s in detector.detect(ph_txt) if s.entity_type is EntityType.PHONE
        ] == exp, ph_txt

    for non_ph in (
        "كنت شغال من 2024-02-01 - 2024-05-31",  # #43
        "المواد 20 41 42 43 444",  # #43
        "رقم الفاتورة 0212345678",  # #50
        "رقم القضية 03 1234567",  # #50
        "إيصال رقم 0501234567",  # #50
        "السعر 1200.50 1500",
        "من 10/2024 2025",
    ):
        assert [
            s.text for s in detector.detect(non_ph) if s.entity_type is EntityType.PHONE
        ] == [], non_ph

    # #52: phone split by newline in Turn 1 matches escaped \n inside JSON in Turn 2.
    _t1_52, t2_52 = _run_turns(["010\n12345678", r'{"p":"010\n12345678"}'])
    assert "010\\n12345678" not in t2_52

    # #40, #48, #49: plates (tatweel, dots, false positives, joined-word Turn-2 guard).
    for pl_txt, exp in (
        ("سيارة أ هـ ج 1234", ["أ هـ ج 1234"]),
        ("عربيتي س هـ 1234", ["س هـ 1234"]),
        ("رقم اللوحة أ.ب.ج 1234", ["أ.ب.ج 1234"]),
        ("عربيتي م و 2025", ["م و 2025"]),
        ("سيارتي أ و ب 2000", ["أ و ب 2000"]),
        ("لوحة ج م 5000", ["ج م 5000"]),
    ):
        assert [
            s.text
            for s in detector.detect(pl_txt)
            if s.entity_type is EntityType.CAR_PLATE
        ] == exp, pl_txt

    for non_pl in (
        "سنة 2024 م و 2025 م",
        "مبلغ ج م 5000",
        "بين أ و ب 2000 جنيه",
    ):
        assert [
            s.text
            for s in detector.detect(non_pl)
            if s.entity_type is EntityType.CAR_PLATE
        ] == [], non_pl

    _t1_40, t2_40 = _run_turns(["عربيتي أ ب ج 1234", "أ.ب.ج 1234"])
    assert "[لوحة_سيارة_1]" in t2_40

    _t1_49a, t2_49a = _run_turns(["عربيتي ع ا م 2024", "صدر القانون عام 2024"])
    assert t2_49a == "صدر القانون عام 2024"
    _t1_49b, t2_49b = _run_turns(["سيارتي م ص ر 2025", "القانون في مصر 2025"])
    assert t2_49b == "القانون في مصر 2025"

    # #41 & #42: chained places/qualifiers without comma; stop swallowing narrative.
    for addr_txt, exp in (
        (
            "14 شارع النصر، القاهرة الدور الخامس شقة 12",
            ["14 شارع النصر، القاهرة الدور الخامس شقة 12"],
        ),
        (
            "14 شارع النصر، مدينة نصر الحي السابع شقة 5",
            ["14 شارع النصر، مدينة نصر الحي السابع شقة 5"],
        ),
        ("14 شارع النصر، الشقة إيجار قديم والمالك رافع قضية طرد", ["14 شارع النصر"]),
        ("14 شارع النصر، الإيجار اتأخر شهرين، القاهرة", ["14 شارع النصر"]),
        ("ساكن في 14 شارع النصر، المعادي ومحتاج مساعدة", ["14 شارع النصر، المعادي"]),
    ):
        assert [
            s.text
            for s in detector.detect(addr_txt)
            if s.entity_type is EntityType.ADDRESS
        ] == exp, addr_txt

    # #563 merge: sentence-final email with period is detected.
    assert [
        s.text
        for s in detector.detect("ايميلي sara.m@gmail.com.")
        if s.entity_type is EntityType.EMAIL
    ] == ["sara.m@gmail.com"]

    # Post-gate regression tests (PR #602 Round-4 preflight + security audit):
    # (a) Stored 1-word "علي" must redact real names/PII while keeping "على" prose.
    for ali_t2 in (
        "علي السيد رفض الدفع",
        "علي الشريف حضر الجلسة",
        "علي انور عايز استشارة",
        "علي أنور رفض",
        "علي ماجد موقع العقد",
        "علي راسم رفض",
        "علي كلثوم",
        "علي رقم 01012345678",
        "على علي أن يدفع",
    ):
        _t1, t2 = _run_turns(["اسمي علي", ali_t2])
        assert "[شخص_1]" in t2, (ali_t2, t2)

    # (b) Address resume after embedded phone/email even when span ended right before.
    for addr_res, must_hide in (
        ("14 شارع النصر، القاهرة الدور الخامس 01122334455 شقة 5", "شقة 5"),
        ("14 شارع النصر، الدور الخامس 01122334455 شقة5", "شقة5"),
        ("14 شارع النصر، sara.m@gmail.com. شقة 5", "شقة 5"),
    ):
        (out_res,) = _run_turns([addr_res])
        assert must_hide not in out_res, (addr_res, out_res)

    # (c) Double tatweel, ZWC "و" plates, and uncued non-year "و" plate.
    for pl_g, exp_pl in (
        ("عربيتي أ هــ ج 1234", ["أ هــ ج 1234"]),
        ("س\u200bو\u200b5678", ["س\u200bو\u200b5678"]),
        ("م\u200bو\u200b2025", ["م\u200bو\u200b2025"]),
        ("أ و 1234", ["أ و 1234"]),
    ):
        assert [
            s.text
            for s in detector.detect(pl_g)
            if s.entity_type is EntityType.CAR_PLATE
        ] == exp_pl, pl_g

    # (d) Real mobiles never suppressed by ISO-date / ref-cue guards; flexible landline.
    for ph_g, exp_ph in (
        ("010-2024-02-01", ["010-2024-02-01"]),
        ("رقم حساب +20  01012345678", ["+20  01012345678"]),
        ("02 234 56 789", ["02 234 56 789"]),
        ("03 12 34 567", ["03 12 34 567"]),
    ):
        assert [
            s.text for s in detector.detect(ph_g) if s.entity_type is EntityType.PHONE
        ] == exp_ph, ph_g
    assert [
        s
        for s in detector.detect("رقمي 10–2024–2025")
        if s.entity_type is EntityType.PHONE
    ] == []
    _t1_sp, t2_sp = _run_turns(["01012345678", "010  -  12345678"])
    assert t2_sp == "[هاتف_1]"

    # (e) Full Stack Developer & Egyptian place names ("بيلا", "اتصالات").
    assert [
        s
        for s in detector.detect("أنا Full Stack Developer هنا")
        if s.entity_type is EntityType.PERSON
    ] == []
    assert [
        s.text
        for s in detector.detect("14 شارع النصر، بيلا، كفر الشيخ")
        if s.entity_type is EntityType.ADDRESS
    ] == ["14 شارع النصر، بيلا، كفر الشيخ"]
    assert [
        s.text
        for s in detector.detect("14 شارع النصر، مكتب اتصالات، القاهرة")
        if s.entity_type is EntityType.ADDRESS
    ] == ["14 شارع النصر، مكتب اتصالات، القاهرة"]

    # (f) Direct _address_continuation_len stays strictly O(N).
    import time

    from services.llm.redaction.detector_rules import _address_continuation_len

    _address_continuation_len("الدور 1 " * 10)
    t0 = time.perf_counter()
    _address_continuation_len("الدور 1 " * 1500)
    t1 = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()
    _address_continuation_len("الدور 1 " * 3000)
    t2 = (time.perf_counter() - t0) * 1000
    assert t2 / max(t1, 1.0) < 3.5, (t1, t2)
    assert t2 < 450, t2


def test_scrum_481_pr_602_round5_regressions() -> None:
    """PR #602 Round-5: Noura #1-#12 verbatim + sibling edge cases."""
    from services.llm.redaction import (
        InMemoryPlaceholderStore,
        PlaceholderFilter,
        redaction_scope,
    )

    detector = RuleBasedDetector()

    def _run_turns(turns: list[str]) -> list[str]:
        flt = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        outs: list[str] = []
        with redaction_scope("conversation", uuid.uuid4()):
            for text in turns:
                call = flt.prepare([LLMMessage.user(text)])
                outs.append(call.messages[0].content)
        return outs

    # #1: Bare 10-digit mobile with separators between any digits.
    for ph_txt, exp in (
        ("رقمي 100 123 4567", ["100 123 4567"]),
        ("رقمي 100-123-4567", ["100-123-4567"]),
        ("رقمي 10–2024–2025", []),
        ("من 10 2024 2025", []),
    ):
        assert [
            s.text for s in detector.detect(ph_txt) if s.entity_type is EntityType.PHONE
        ] == exp, ph_txt

    # #2: Unlisted first name + plausible 2nd name word after أ./المحامي.
    for p_txt, exp in (
        ("أ. شهيرة كامل حضرت", ["شهيرة كامل"]),
        ("المحامي شهير فؤاد حضر", ["شهير فؤاد"]),
        ("أ. زينهم كامل حضر", ["زينهم كامل"]),
        ("المحامي برعي فؤاد حضر", ["برعي فؤاد"]),
        ("د. شهادة الخبرة", []),
        ("د. عقد العمل", []),
        ("أ. عقد العمل", []),
        ("المحامي بتاعي مش بيرد", []),
    ):
        assert [
            s.text for s in detector.detect(p_txt) if s.entity_type is EntityType.PERSON
        ] == exp, p_txt

    # #3: Job words allowed as surnames after titles or اسمي (not weak أنا).
    for p_txt, exp in (
        ("السيد محمد نجار", ["محمد نجار"]),
        ("اسمي محمد نجار", ["محمد نجار"]),
        ("الدكتور محمد نجار", ["محمد نجار"]),
    ):
        assert [
            s.text for s in detector.detect(p_txt) if s.entity_type is EntityType.PERSON
        ] == exp, p_txt
    (t1_job,) = _run_turns(["أنا رفعت السيد محاسب"])
    assert "رفعت السيد" not in t1_job
    assert "محاسب" in t1_job

    # #4: First name + السيد + surname hides the whole name.
    for p_txt, exp in (
        ("كلمت أحمد السيد محمود", ["أحمد السيد محمود"]),
        ("على السيد محمود", ["محمود"]),
        ("باسم السيد محمود", ["محمود"]),
    ):
        assert [
            s.text for s in detector.detect(p_txt) if s.entity_type is EntityType.PERSON
        ] == exp, p_txt

    # #5: على inside names kept only at end or before known name.
    t1_ala, t2_ala = _run_turns(["وقع السيد أحمد على عقد", "أحمد رفض الدفع"])
    assert "على عقد" in t1_ala
    assert "أحمد" not in t1_ala
    assert t2_ala == "[شخص_1] رفض الدفع"
    for p_txt, exp in (
        ("السيد أحمد على حسن", ["أحمد على حسن"]),
        ("السيد أحمد على", ["أحمد على"]),
        ("السيد أحمد على حضر", ["أحمد على"]),
    ):
        assert [
            s.text for s in detector.detect(p_txt) if s.entity_type is EntityType.PERSON
        ] == exp, p_txt

    # #6: Adjective-ambiguous names in و-chains with surname or dual/plural verb.
    for p_txt, exp in (
        ("السيد أحمد وشريف محمود حضرا", ["أحمد", "شريف محمود"]),
        ("السيد أحمد وشريف حضرا", ["أحمد", "شريف"]),
        ("السيد أحمد وشريف حضروا", ["أحمد", "شريف"]),
        ("السيد أحمد وكريم الأخلاق", ["أحمد"]),
        ("السيد أحمد وعادل في حكمه", ["أحمد"]),
    ):
        assert [
            s.text for s in detector.detect(p_txt) if s.entity_type is EntityType.PERSON
        ] == exp, p_txt

    # #7: Generic street/road heads are NOT generic with a number or known place.
    for a_txt, exp in (
        ("ساكن في شارع عام 1973، المعادي", ["شارع عام 1973، المعادي"]),
        ("طريق العمل الجديد 5", ["طريق العمل الجديد 5"]),
        ("ساكن في شارع عام، المعادي", ["شارع عام، المعادي"]),
        ("شارع تجاري كبير لمدة سنتين", []),
        ("برج المراقبة في الموقع بيشتغل ٢٤ ساعة", []),
    ):
        assert [
            s.text
            for s in detector.detect(a_txt)
            if s.entity_type is EntityType.ADDRESS
        ] == exp, a_txt

    # #8: Require known first name after الدكتور / المهندس.
    for p_txt, exp in (
        ("الدكتور نصحني بالراحة", []),
        ("الدكتور كتبلي اجازة", []),
        ("المهندس قالي المبنى سليم", []),
        ("الدكتور طارق حسن", ["طارق حسن"]),
        ("المهندس كريم عادل", ["كريم عادل"]),
    ):
        assert [
            s.text for s in detector.detect(p_txt) if s.entity_type is EntityType.PERSON
        ] == exp, p_txt

    # #9: Exclude engine size and car colors/specs from plates.
    for pl_txt in (
        "سيارة 1600 سي سي",
        "سيارة فضي 2018",
        "سيارة بني 2019",
        "سيارة 2018 بيج",
        "عربية 1500 سي سي",
    ):
        assert [
            s.text
            for s in detector.detect(pl_txt)
            if s.entity_type is EntityType.CAR_PLATE
        ] == [], pl_txt

    # #10: Repeated non-word plates redact on Turn 2 without a vehicle cue.
    t1_pl, t2_pl = _run_turns(["عربيتي أبج 1234", "أبج 1234 اتسرقت امبارح"])
    assert "[لوحة_سيارة_1]" in t1_pl
    assert t2_pl == "[لوحة_سيارة_1] اتسرقت امبارح"
    for t1_word, t2_word in (
        ("لوحة عام 2024", "عام 2024 كان صعب"),
        ("لوحة مصر 2025", "مصر 2025 فيها قانون"),
        ("لوحة من 500", "أكثر من 500 جنيه"),
    ):
        _t1_w, t2_w = _run_turns([t1_word, t2_word])
        assert t2_w == t2_word, (t1_word, t2_w)

    # #11: Possessive vehicle words shared between detector and filter.
    for pl_txt in (
        "سيارته أبج 1234",
        "لوحتها أبج 1234",
        "سيارتي رقمها أبج 1234",
    ):
        assert [
            s.text
            for s in detector.detect(pl_txt)
            if s.entity_type is EntityType.CAR_PLATE
        ] == ["أبج 1234"], pl_txt

    # #12: Single unlisted first names after اسمي (while blocking non-name exceptions).
    for p_txt, exp in (
        ("اسمي شهيرة", ["شهيرة"]),
        ("اسمي نهاد", ["نهاد"]),
        ("اسمي زينهم", ["زينهم"]),
        ("اسمي اتكتب غلط في العقد", []),
        ("اسمي موجود في العقد", []),
        ("اسمي الثلاثي مش مكتوب", []),
        ("اسمي ظاهر في الكشف", []),
        ("اسمي فاضي", []),
        ("اسمي نازل في القرعة", []),
        ("اسمي ثنائي بس", []),
        ("اسمي محذوف من السيستم", []),
        ("اسمي \u200bشهيرة", ["شهيرة"]),
        ("اسمي\xa0\u200bشهيرة", ["شهيرة"]),
    ):
        assert [
            s.text for s in detector.detect(p_txt) if s.entity_type is EntityType.PERSON
        ] == exp, p_txt

    # Dual Goldfish Gate regression cases (obfuscation, السيد, على, plates, jobs, addr).
    for ph_g, exp_ph in (
        ("رقمي 10 12 34 56 78", ["10 12 34 56 78"]),
        ("موبايلي 1012-3456-78", ["1012-3456-78"]),
        ("رقمي 10\u200b1234\u200b5678", ["10\u200b1234\u200b5678"]),
        ("رقمي 10\u20092024\u20092025", []),
        ("10\u200920\u200930\u200940\u200950", []),
        ("مبالغ 1000 500 200", []),
        ("أيام 12 05 2025 14", []),
    ):
        assert [
            s.text for s in detector.detect(ph_g) if s.entity_type is EntityType.PHONE
        ] == exp_ph, ph_g

    for p_g, exp_p in (
        ("أ. \u200bشهيرة كامل حضرت", ["شهيرة كامل"]),
        ("أ. \u202eشهيرة كامل حضرت", ["شهيرة كامل"]),
        ("أ. شروط تعاقد", []),
        ("أ. مادة قانونية", []),
        ("أ. شهادة ميلاد", []),
        ("المحامي حجز جلسة", []),
        ("المحامي ضحك عليا", []),
        ("السيد أحمد مدير المبيعات", ["أحمد"]),
        ("السيد محمد محامي بالنقض", ["محمد"]),
        ("السيد أحمد مهندس معماري", ["أحمد"]),
        ("اسمي سارة محاسبة في شركة", ["سارة"]),
        ("السيد أحمد والسيد محمود", ["أحمد", "محمود"]),
        ("كلمت أحمد والسيد محمود", ["محمود"]),
        ("كلمت أَحْمَد السيد محمود", ["أَحْمَد السيد محمود"]),
        ("كلمت أحمـد السيد محمود", ["أحمـد السيد محمود"]),
        ("كلمت وأحمد السيد محمود", ["أحمد السيد محمود"]),
        ("أحمد السيد رفض الدفع", ["أحمد السيد"]),
        ("محمد السيد حضر الجلسة", ["محمد السيد"]),
        ("دفع عادل السيد مبلغ", ["عادل السيد"]),
        ("الدكتور طارق قاللي", ["طارق"]),
        ("السيد أحمد وشريف محاسب", ["أحمد", "شريف"]),
        ("السيد أحمد وشريف يجتمعون", ["أحمد", "شريف"]),
        ("السيد أحمد وعادل بحكمه", ["أحمد"]),
        ("السيد أحمد ونجاح المشروع", ["أحمد"]),
        ("حصل السيد أحمد على رفض طلب", ["أحمد"]),
        ("وافق السيد أحمد على وقف", ["أحمد"]),
    ):
        assert [
            s.text for s in detector.detect(p_g) if s.entity_type is EntityType.PERSON
        ] == exp_p, p_g

    for t_ala_1, t_ala_keep in (
        ("وقع السيد أحمد على طلب", "على طلب"),
        ("وقع السيد أحمد على دفع", "على دفع"),
    ):
        o1, o2 = _run_turns([t_ala_1, "أحمد رفض الدفع"])
        assert t_ala_keep in o1, (t_ala_1, o1)
        assert o2 == "[شخص_1] رفض الدفع", (t_ala_1, o2)

    for pl_g, exp_pl in (
        ("لوحة رقم سي 1234 سي", ["سي 1234"]),
        ("عربيتي رقمها سي 1234 سي", ["سي 1234"]),
        ("عندي س ي 1234 سي", ["س ي 1234"]),
        ("سيارتي سس 1234", ["سس 1234"]),
        ("سيارة 1600 س س", []),
        ("سيارة 1600 س.س", []),
        ("سيارة 1600 س-س", []),
        ("سيارة 1600 سـي سـي", []),
        ("عربيتي 1600 س س", []),
        ("سيارة 2020 موف", []),
    ):
        assert [
            s.text
            for s in detector.detect(pl_g)
            if s.entity_type is EntityType.CAR_PLATE
        ] == exp_pl, pl_g

    for a_g in (
        "شارع عام قانون رقم 14 لسنة 2025",
        "برج سكني بمقدم 100000 جنيه",
        "طريق جديد بطول 50 كم",
        "برج جديد فيه 5 أدوار",
        "شارع عام 123م",
    ):
        assert [
            s.text for s in detector.detect(a_g) if s.entity_type is EntityType.ADDRESS
        ] == [], a_g

    _t1_x, t2_x = _run_turns(["عربيتي أ ك س 1234", "اكس 1234 اتسرقت"])
    assert "[لوحة_سيارة_1]" in t2_x, t2_x
    for t1_w, t2_w in (
        ("لوحة آخر 2024", "آخر 2024 كان صعب"),
        ("لوحة عدد 2024", "عدد 2024 كبير"),
        ("لوحة مدة 2024", "مدة 2024 انتهت"),
        ("لوحة طلب 2024", "طلب 2024 مرفوض"),
        ("لوحة أمر 2024", "أمر 2024 صادر"),
        ("لوحة نصر 2025", "نصر 2025 كسب"),
    ):
        _tw1, tw2 = _run_turns([t1_w, t2_w])
        assert tw2 == t2_w, (t1_w, tw2)

    # Canonicalization & closed-rule regression cases (Dual Goldfish Round-5).
    for ph_c, exp_ph in (
        ("رقمي\u200b 10 12 34 56 78", ["10 12 34 56 78"]),
        ("رقمي\u200910 12 34 56 78", ["10 12 34 56 78"]),
        ("رقمي\u202e10 12 34 56 78", ["10 12 34 56 78"]),
        ("رقمى 10 12 34 56 78", ["10 12 34 56 78"]),
        ("رَقْمِي 10 12 34 56 78", ["10 12 34 56 78"]),
        ("رقـمي 10 12 34 56 78", ["10 12 34 56 78"]),
        ("رقمي هو 10 12 34 56 78", ["10 12 34 56 78"]),
        (
            "رقمي 100\u200b\u200b\u200b\u200b1234567",
            ["100\u200b\u200b\u200b\u200b1234567"],
        ),
        ("من 10\u200b2024\u200b2025", []),
        ("سجل تجاري 100 123 4567", []),
    ):
        assert [
            s.text for s in detector.detect(ph_c) if s.entity_type is EntityType.PHONE
        ] == exp_ph, ph_c

    for p_c, exp_p in (
        ("أ.\u200bشهيرة كامل حضرت", ["شهيرة كامل"]),
        ("أ.\u2009شهيرة كامل حضرت", ["شهيرة كامل"]),
        ("أ. شه\u200bيرة كامل حضرت", ["شه\u200bيرة كامل"]),
        ("المحامي\u200b شهير فؤاد حضر", ["شهير فؤاد"]),
        ("اسمي\u200bشهيرة", ["شهيرة"]),
        ("اسمي شه\u200bيرة", ["شه\u200bيرة"]),
        ("اسمي أحم\u200bد كامل", ["أحم\u200bد كامل"]),
        ("السَّيِّد أحمد محمود", ["أحمد محمود"]),
        ("السـيد أحمد محمود", ["أحمد محمود"]),
        ("الدُّكْتُور طارق حسن", ["طارق حسن"]),
        ("المُهَنْدِس كريم عادل", ["كريم عادل"]),
        ("كلمت أحمد السَّيِّد محمود", ["أحمد السَّيِّد محمود"]),
        ("كلمت أحمد\u200b السيد محمود", ["أحمد\u200b السيد محمود"]),
        ("أحمد السيد\u200b محمود", ["أحمد السيد\u200b محمود"]),
        ("أحمد السيد، محمود", ["أحمد السيد"]),
        ("أحمد السيد المدير", ["أحمد السيد"]),
        ("كلمت أحمد السيد امبارح", ["أحمد السيد"]),
        ("قرار صالح السيد محمود", ["محمود"]),
        ("مبلغ كامل السيد محمود", ["محمود"]),
        ("الدكتور شهيرة كامل", ["شهيرة كامل"]),
        ("المهندس شهير فؤاد", ["شهير فؤاد"]),
        ("الدكتور عادل", ["عادل"]),
        ("أ. شهيرة نجار", ["شهيرة نجار"]),
        ("ا. شهيرة كامل حضرت", ["شهيرة كامل"]),
        ("السيد أحمد على رفض", ["أحمد على"]),
        ("السيد أحمد على سافر", ["أحمد على"]),
        ("السيد أحمد وأمل جديد", ["أحمد"]),
        ("السيد أحمد ورضا تام", ["أحمد"]),
        ("السيد أحمد وحسن النية", ["أحمد"]),
        ("السيد أحمد وشريف تماماً", ["أحمد"]),
        ("السيد أحمد وناصر للقضية", ["أحمد", "ناصر"]),
        ("المحامي شاف محمد", []),
        ("أ. شهادة حسن", []),
        ("د. فحوصات علي", []),
        ("اسمي متاح", []),
        ("اسمي خطأ", []),
        ("اسمي سليم", ["سليم"]),
        ("اسمي واضح", []),
        ("اسمي كذا", []),
        ("اسمي معروف", []),
    ):
        assert [
            s.text for s in detector.detect(p_c) if s.entity_type is EntityType.PERSON
        ] == exp_p, p_c

    for pl_c, exp_pl in (
        ("سيارتي 1234 سس", ["1234 سس"]),
        ("سيارتي 1234 س س", ["1234 س س"]),
        ("عربيتي 1234 سـس", ["1234 سـس"]),
        ("سيارتي 1234 س\u200bس", ["1234 س\u200bس"]),
        ("سيارة 1600 سي.سي", []),
        ("سيارة 1600 سي-سي", []),
        ("سيارة 1600 س ي س ي", []),
        ("سيارة 1600 سي\u200bسي", []),
        ("سيارة 1600 سى سى", []),
        ("لوحة 1600 سي سي", []),
        ("سيارة ف ض ي 2018", []),
        ("سيارة 2020 جري", []),
        ("سيارة جير 2018", []),
    ):
        assert [
            s.text
            for s in detector.detect(pl_c)
            if s.entity_type is EntityType.CAR_PLATE
        ] == exp_pl, pl_c
    _t1_si, t2_si = _run_turns(["سيارتي سي 1234", "سي 1234 اتسرقت"])
    assert "[لوحة_سيارة_1]" in t2_si, t2_si

    for a_c in (
        "شارع عام 123\u200bم",
        "برج سكني بمقدم 100000 دولار",
        "برج سكني بمساحة 150 م2",
        "برج سكني مكون من 10 طابق",
        "برج سكني 12 شقق",
        "برج سكني جديد 500 وحدة",
        "شارع عام 123 م\u200b2",
        "برج سكني 150 م\u200b٢",
        "برج سكني جديد 500 وحدة\u200bسكنية",
    ):
        assert [
            s.text for s in detector.detect(a_c) if s.entity_type is EntityType.ADDRESS
        ] == [], a_c

    # Final Goldfish micro-pass: mixed ZWC, multi-word cues, non-eng سس, سي T2, على.
    for ph_f, exp_f in (
        ("رقمي\u200bهو 10 12 34 56 78", ["10 12 34 56 78"]),
        ("اتصل\u200bعلي 10 12 34 56 78", ["10 12 34 56 78"]),
        ("رقمي 1\u200b00 123 4567", ["1\u200b00 123 4567"]),
        ("رقمي 0\u200b1\u200b0 1234 5678", ["0\u200b1\u200b0 1234 5678"]),
        ("رقمي 100\u200b\u2009123 4567", ["100\u200b\u2009123 4567"]),
        ("سجل\u200bتجاري 100 123 4567", []),
    ):
        assert [
            s.text for s in detector.detect(ph_f) if s.entity_type is EntityType.PHONE
        ] == exp_f, ph_f

    for p_f, exp_p in (
        ("اسمي م\u200bحمود\u200bعلى", ["م\u200bحمود\u200bعلى"]),
        ("اسمي م\u200bحمود\u200bحسن", ["م\u200bحمود\u200bحسن"]),
        ("السيد أحمد على رفض الطلب", ["أحمد على"]),
        ("السيد أحمد على دفع المبلغ", ["أحمد على"]),
        ("السيد أحمد على قال", ["أحمد على"]),
        ("السيد أحمد على مات", ["أحمد على"]),
        ("اسمي إيه", []),
        ("اسمي ايه", []),
    ):
        assert [
            s.text for s in detector.detect(p_f) if s.entity_type is EntityType.PERSON
        ] == exp_p, p_f

    for pl_f, exp_pl in (
        ("سيارة 1234 سس", ["1234 سس"]),
        ("سيارة 1234 س س", ["1234 س س"]),
        ("عربيتي\u200bأبج 1234", ["أبج 1234"]),
        ("سيارتي\u2009أبج 1234", ["أبج 1234"]),
        ("سيارته\u200b1234 أبج", ["1234 أبج"]),
    ):
        assert [
            s.text
            for s in detector.detect(pl_f)
            if s.entity_type is EntityType.CAR_PLATE
        ] == exp_pl, pl_f

    _t1_s, t2_s = _run_turns(["سيارتي سي 1234", "سي 1234 سي سي"])
    assert "[لوحة_سيارة_1]" in t2_s, t2_s
    for w_fp in ("سكن", "سفر", "نفع", "منع", "قطع", "ملك", "وصل", "سلف"):
        _w1, w2 = _run_turns([f"لوحة {w_fp} 2024", f"{w_fp} 2024 مهم"])
        assert w2 == f"{w_fp} 2024 مهم", (w_fp, w2)
