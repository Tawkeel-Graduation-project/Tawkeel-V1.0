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
