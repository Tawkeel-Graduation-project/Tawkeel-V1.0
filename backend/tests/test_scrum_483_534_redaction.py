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


def test_scrum_529_case_numbers_and_ibans_detected_without_redacting_laws() -> None:
    """SCRUM-529: detect Egyptian case numbers and IBANs; never redact law numbers."""
    import time

    detector = RuleBasedDetector()

    # Case numbers across lawsuits, police reports, colon headers, harakat,
    # proclitics, plurals, slash forms, RTL year-first, and >60-char clauses.
    case_samples = [
        ("والدعوى مقيدة برقم ٢٣٤٥ لسنة ٢٠٢٥ عمال كلي الجيزة.", "٢٣٤٥ لسنة ٢٠٢٥"),
        ("تم تحرير محضر برقم ١٥٤٢ لسنة ٢٠٢٤ إداري الدقي.", "١٥٤٢ لسنة ٢٠٢٤"),
        ("رقم الدعوى ٧٧٨ لسنة ٢٠٢٣ مدني كلي.", "٧٧٨ لسنة ٢٠٢٣"),
        ("الحكم الصادر في الدعوى ٤٤١ لسنة ٢٠٢٢ عمال جزئي.", "٤٤١ لسنة ٢٠٢٢"),
        ("حسب محضر الشرطة رقم ٩٠١٢ لسنة ٢٠٢٥ جنح.", "٩٠١٢ لسنة ٢٠٢٥"),
        ("قضية رقم 1234 لسنه 2025 جنايات القاهرة.", "1234 لسنه 2025"),
        ("القضية رقم 88/2025 مستأنف.", "88/2025"),
        ("محضر الشرطة 450 / 2024 إداري.", "450 / 2024"),
        ("صدر حكم رقم 99 لِسَنَةِ 2023 عمال جزئي.", "99 لِسَنَةِ 2023"),
        ("رقم الدعوى: ٢٣٤٥ لسنة ٢٠٢٥", "٢٣٤٥ لسنة ٢٠٢٥"),
        ("القضية رقم: 88/2025", "88/2025"),
        ("محضر: 450/2024", "450/2024"),
        ("الدعوى رقم 2345 سنة 2025", "2345 سنة 2025"),
        ("الدعوى رقم 2345\u00a0لسنة\u200e 2025", "2345\u00a0لسنة\u200e 2025"),
        ("بالنسبة للدعوى رقم 2345 لسنة 2025", "2345 لسنة 2025"),
        ("وبالدعوى رقم 2345 لسنة 2025", "2345 لسنة 2025"),
        ("للقضية رقم 778 لسنة 2023", "778 لسنة 2023"),
        ("في القضايا أرقام 100 لسنة 2024", "100 لسنة 2024"),
        ("عملت بلاغ رقم 1234 لسنة 2025 في القسم", "1234 لسنة 2025"),
        ("جنح رقم 500 لسنة 2025 قسم أول", "500 لسنة 2025"),
        ("الدعوى العمالية رقم 88/2025", "88/2025"),
        ("محضر إداري رقم 1542/2024", "1542/2024"),
        ("القضية مقيدة برقم 1234/2025", "1234/2025"),
        ("القَضِيَّة رقم 88/2025", "88/2025"),
        ("القضية (123/2025)", "123/2025"),
        ("القضية رقم 2025/88", "2025/88"),
        ("الدعوى رقم ٢٠٢٥/٢٣٤٥", "٢٠٢٥/٢٣٤٥"),
        (
            "رفع الموكل دعوى تعويض عن الفصل التعسفي ومستحقات الإجازات السنوية "
            "والأجر المتأخر برقم 2345 لسنة 2025 ضد الشركة.",
            "2345 لسنة 2025",
        ),
        (
            "طبقاً لقانون العمل رقم 14 لسنة 2025 بالنسبة للدعوى رقم 2345 لسنة 2025.",
            "2345 لسنة 2025",
        ),
    ]
    for text, expected in case_samples:
        found = [
            s for s in detector.detect(text) if s.entity_type is EntityType.CASE_NUMBER
        ]
        assert [(s.text, text[s.start : s.end]) for s in found] == [
            (expected, expected)
        ], text

    # Law / decree / non-case numbers MUST NEVER be redacted (including لل/وبال
    # proclitics, RAG <source> blocks, Civil/Commercial Code, and >60-char titles).
    non_case_samples = [
        "ما هي مدة الإجازة السنوية وفقاً للمادة ١٢٧ من قانون العمل رقم ١٤ لسنة ٢٠٢٥؟",
        "القانون رقم 151 لسنة 2020 بإصدار قانون حماية البيانات الشخصية",
        "بقانون 12 لسنة 2003 الملغى وقانون 14 لسنة 2025 الجديد",
        "قرار وزير العمل رقم 50 لسنة 2025 بشأن ساعات العمل",
        "المرسوم بقانون رقم 5 لسنة 2011 واللائحة التنفيذية رقم 20 لسنة 2020",
        "الطلب رقم 2025/0456 لسه تحت المراجعة.",
        "اتفصلت يوم 15/3/2025 وكان مرتبي 8500 جنيه.",
        "أقامت الموكلة الدعوى استناداً للقانون رقم 14 لسنة 2025.",
        "في هذه القضية نستند للقانون رقم 151 لسنة 2020.",
        "وفقاً للقانون 14 لسنة 2025 عمال.",
        "في القضية المذكورة وبالقانون رقم 14 لسنة 2025.",
        "طبقاً للقرار رقم 10 لسنة 2024 عمال.",
        "رفعت الدعوى تطبيقاً للقرار رقم 50 لسنة 2025.",
        "طبقاً للقانون رقم 131 لسنة 1948 المدني.",
        "وفقاً للقانون رقم 17 لسنة 1999 التجاري.",
        "قانون حالات وإجراءات الطعن أمام محكمة النقض رقم 57 لسنة 1959.",
        "قرار رئيس مجلس الوزراء بشأن التظلم رقم 10 لسنة 2020.",
        (
            "قانون تنظيم بعض أوضاع وإجراءات التقاضي في مسائل الأحوال الشخصية "
            "رقم 1 لسنة 2000 محكمة الأسرة."
        ),
        (
            '<source id="S1" name="قانون العمل رقم 14 لسنة 2025">'
            "المادة 127: للعامل الحق في رفع دعوى أمام المحكمة العمالية "
            "وفقاً للقانون رقم 14 لسنة 2025.</source>"
        ),
    ]
    for text in non_case_samples:
        case_hits = [
            s for s in detector.detect(text) if s.entity_type is EntityType.CASE_NUMBER
        ]
        assert case_hits == [], (text, case_hits)

    # Mixed sentences: redact the case number, preserve the law citation untouched.
    for mixed in (
        "الدعوى رقم 2345 لسنة 2025 عمال كلي وفقاً لقانون العمل رقم 14 لسنة 2025.",
        "الدعوى رقم 2345 لسنة 2025 عمال كلي وفقاً للقانون رقم 14 لسنة 2025.",
    ):
        mixed_cases = [
            s.text
            for s in detector.detect(mixed)
            if s.entity_type is EntityType.CASE_NUMBER
        ]
        assert mixed_cases == ["2345 لسنة 2025"], mixed

    # IBANs: Egyptian (compact, spaced, double-spaced, NBSP, Unicode dash, LRM,
    # lowercase, Arabic-Indic) & international (exact length, no greedy trailing).
    iban_samples = [
        (
            "حسابي EG380019000500000000263180002 للتحويل.",
            "EG380019000500000000263180002",
        ),
        (
            "آيبان EG38 0019 0005 0000 0000 2631 8000 2.",
            "EG38 0019 0005 0000 0000 2631 8000 2",
        ),
        (
            "حساب EG38  0019\u00a00005\u20130000\u200e0000263180002.",
            "EG38  0019\u00a00005\u20130000\u200e0000263180002",
        ),
        (
            "حساب eg80-0002-0001-5678-9012-3451-8000-2، شكراً",
            "eg80-0002-0001-5678-9012-3451-8000-2",
        ),
        (
            "آيبان EG٣٨٠٠١٩٠٠٠٥٠٠٠٠٠٠٠٠٢٦٣١٨٠٠٠٢.",
            "EG٣٨٠٠١٩٠٠٠٥٠٠٠٠٠٠٠٠٢٦٣١٨٠٠٠٢",
        ),
        (
            "EG38\u00a029901011234567\u00a000000026318",
            "EG38\u00a029901011234567\u00a000000026318",
        ),
        (
            "SA0380000000608010167519 USD 5000",
            "SA0380000000608010167519",
        ),
        (
            "sa03 8000 0000 6080 1016 7519 FOR SALARY",
            "sa03 8000 0000 6080 1016 7519",
        ),
        (
            "GB29 NWBK 6016 1331 9268 19 BANK TRANSFER",
            "GB29 NWBK 6016 1331 9268 19",
        ),
        (
            "DE89 3704 0044 0532 0130 00 EUR 500",
            "DE89 3704 0044 0532 0130 00",
        ),
        (
            "AE 07 0331 2345 6789 0123 456",
            "AE 07 0331 2345 6789 0123 456",
        ),
    ]
    for text, expected in iban_samples:
        spans = detector.detect(text)
        assert [(s.entity_type, s.text) for s in spans] == [
            (EntityType.IBAN, expected)
        ], text

    # Non-IBAN alphanumeric reference codes and wrong-length EG strings must not match.
    for non_iban in (
        "IN2025-000123456",
        "PO2025-1234567890",
        "TX20260101123456",
        "AB1234567890123456",
        "EG20250000123456",
        "EG38001900050000000026318000201",
    ):
        iban_hits = [
            s for s in detector.detect(non_iban) if s.entity_type is EntityType.IBAN
        ]
        assert iban_hits == [], (non_iban, iban_hits)

    # Spaced IBAN containing mobile/NID-like digits must remain a single IBAN span.
    spaced_with_mobile_like = "آيبان EG38 0101 2345 6789 0000 2631 8000 2"
    assert [
        (s.entity_type, s.text) for s in detector.detect(spaced_with_mobile_like)
    ] == [(EntityType.IBAN, "EG38 0101 2345 6789 0000 2631 8000 2")]

    # Span-collision anti-leak checks: ADDRESS+IBAN, ADDRESS+CASE_NUMBER, PERSON+IBAN.
    audited: list[list[str]] = []
    flt = build_default_outbound_filter(
        store=InMemoryPlaceholderStore(), audit_writer=audited.append
    )
    with redaction_scope("conversation", uuid.uuid4()):
        addr_iban = (
            "شارع التحرير بالدقي محافظة الجيزة بجوار البنك الأهلي "
            "وحسابي EG380019000500000000263180002"
        )
        p1 = flt.prepare([LLMMessage.user(addr_iban)])
        assert "EG380019000500000000263180002" not in p1.messages[0].content
        assert "019000500000000263180002" not in p1.messages[0].content
        assert "[آيبان_1]" in p1.messages[0].content
        assert "[عنوان_1]" in p1.messages[0].content
        assert audited[-1] == ["address", "iban"]

        addr_case = (
            "شارع التحرير بالدقي محافظة الجيزة مبنى المحكمة العمالية "
            "الدعوى 2345 لسنة 2025 عمال"
        )
        p2 = flt.prepare([LLMMessage.user(addr_case)])
        assert "2345" not in p2.messages[0].content
        assert "[رقم_قضية_1]" in p2.messages[0].content
        assert audited[-1] == ["address", "case_number"]

        person_iban = "الموكل أحمد EG380019000500000000263180002"
        p3 = flt.prepare([LLMMessage.user(person_iban)])
        assert "أحمد" not in p3.messages[0].content
        assert "EG380019000500000000263180002" not in p3.messages[0].content
        assert p3.messages[0].content == "الموكل [شخص_1] [آيبان_1]"
        assert audited[-1] == ["iban", "person"]

    # End-to-end prepare/restore round-trip for case_number + iban + preserved law.
    store = InMemoryPlaceholderStore()
    flt2 = build_default_outbound_filter(store=store, audit_writer=lambda _: None)
    raw_case = "٢٣٤٥ لسنة ٢٠٢٥"
    raw_iban = "EG380019000500000000263180002"
    law_ref = "قانون العمل رقم ١٤ لسنة ٢٠٢٥"
    msg = f"الدعوى مقيدة برقم {raw_case} وحسابي {raw_iban} وفقاً لأحكام {law_ref}."
    with redaction_scope("conversation", uuid.uuid4()):
        prepared = flt2.prepare([LLMMessage.user(msg)])
        sent = prepared.messages[0].content
        assert raw_case not in sent
        assert raw_iban not in sent
        assert "[رقم_قضية_1]" in sent
        assert "[آيبان_1]" in sent
        assert law_ref in sent
        restored = prepared.restore(
            "بخصوص [رقم_قضيه_1] والحساب [ايبان_1] طبقاً لقانون العمل رقم ١٤ لسنة ٢٠٢٥."
        )
        assert raw_case in restored
        assert raw_iban in restored

    # Algorithmic DoS guard: 2,000 IBANs + 2,000 phones must run in O(n log k).
    dense = " ".join(["EG380019000500000000263180002 01012345678"] * 2000)
    t0 = time.perf_counter()
    dense_spans = detector.detect(dense)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert len(dense_spans) == 4000
    assert elapsed_ms < 2000, f"Overlap scan too slow: {elapsed_ms:.1f}ms"

    # Coordinated lists & institutional law titles & month/date guard.
    coord_cases = [
        s.text
        for s in detector.detect(
            "في القضايا أرقام 100 لسنة 2024 و 200 لسنة 2025 ضد الشركة."
        )
        if s.entity_type is EntityType.CASE_NUMBER
    ]
    assert coord_cases == ["100 لسنة 2024", "200 لسنة 2025"]
    assert (
        detector.detect("الدعوى خاضعة للقوانين رقم 12 لسنة 2003 و 14 لسنة 2025.") == []
    )
    assert [
        s.text
        for s in detector.detect(
            "طبقاً لقانون العمل رقم 14 لسنة 2025 في الطعن رقم 500 لسنة 2024."
        )
        if s.entity_type is EntityType.CASE_NUMBER
    ] == ["500 لسنة 2024"]
    assert detector.detect("قانون هيئة قضايا الدولة رقم 75 لسنة 1963.") == []
    assert detector.detect("القضية مؤجلة لشهر 3/2025.") == []

    # ReDoS guard on PlaceholderFilter._value_pattern for CASE_NUMBER with LRM runs,
    # plus slash boundary check so Turn-1 "3/2025" never matches inside "15/3/2025".
    from services.llm.redaction.filter import _value_pattern

    pat_year = _value_pattern(EntityType.CASE_NUMBER, "2345 لسنة 2025")
    pat_slash = _value_pattern(EntityType.CASE_NUMBER, "3/2025")
    assert pat_year is not None and pat_slash is not None
    assert pat_slash.search("اتفصلت يوم 15/3/2025") is None
    assert pat_slash.search("بخصوص 3 / 2025") is not None

    for pat, evil in (
        (pat_year, "2345" + "\u200e" * 500 + "لسنة" + "\u200e" * 500 + "X"),
        (pat_slash, "3" + "\u200e" * 500 + "/" + "\u200e" * 500 + "X"),
    ):
        t_start = time.perf_counter()
        assert pat.search(evil) is None
        assert (time.perf_counter() - t_start) * 1000 < 50


def test_scrum_529_pr_598_review_regressions() -> None:
    """PR #598 review: all 14 Noura + 3 Esraa inline findings."""
    detector = RuleBasedDetector()

    # #1: address remainder after embedded phone is still redacted.
    addr_mid = "شارع النصر رقم 7 موبايل 01012345678 عمارة 5 شقة 3"
    addr_mid_spans = [(s.entity_type, s.text) for s in detector.detect(addr_mid)]
    assert (EntityType.PHONE, "01012345678") in addr_mid_spans
    assert any(
        t is EntityType.ADDRESS and "عمارة 5 شقة 3" in val for t, val in addr_mid_spans
    ), addr_mid_spans
    assert any(
        t is EntityType.ADDRESS and "شارع النصر رقم 7" in val
        for t, val in addr_mid_spans
    ), addr_mid_spans

    # #2: short address before phone is preserved.
    short_addr = "شارع 9 01012345678"
    short_spans = [(s.entity_type, s.text) for s in detector.detect(short_addr)]
    assert (EntityType.ADDRESS, "شارع 9") in short_spans
    assert (EntityType.PHONE, "01012345678") in short_spans

    # #3: person name followed by digit never truncates mid-word.
    for text, expected_name in (
        ("الموكل أحمد2 حضر", "أحمد"),
        ("السيد Ahmed2", "Ahmed"),
    ):
        p_spans = [
            s.text for s in detector.detect(text) if s.entity_type is EntityType.PERSON
        ]
        assert p_spans == [expected_name], (text, p_spans)

    # #4 & #6: Turn-2 stored CASE_NUMBER never redacts law citations or spaced dates.
    store = InMemoryPlaceholderStore()
    flt = build_default_outbound_filter(store=store, audit_writer=lambda _: None)
    with redaction_scope("conversation", uuid.uuid4()):
        flt.prepare([LLMMessage.user("الدعوى رقم 14 لسنة 2025 عمال")])
        law_turn = flt.prepare([LLMMessage.user("راجع قانون العمل رقم 14 لسنة 2025.")])
        assert "قانون العمل رقم 14 لسنة 2025" in law_turn.messages[0].content
        assert "[رقم_قضية_1]" not in law_turn.messages[0].content

    store2 = InMemoryPlaceholderStore()
    flt2 = build_default_outbound_filter(store=store2, audit_writer=lambda _: None)
    with redaction_scope("conversation", uuid.uuid4()):
        flt2.prepare([LLMMessage.user("القضية رقم 3/2025")])
        date_turn = flt2.prepare([LLMMessage.user("فصلوني يوم 15 / 3 / 2025.")])
        assert "15 / 3 / 2025" in date_turn.messages[0].content
        assert "[رقم_قضية_1]" not in date_turn.messages[0].content

    # #5: month/year dates & consecutive year ranges without direct case cue.
    for non_case in (
        "رفعت القضية في 5/2024",
        "دعوى للمطالبة بعلاوة 2024/2025",
    ):
        assert [
            s.text
            for s in detector.detect(non_case)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == [], non_case

    # #7, #8, #9, #10, #15, #16: possessives, judicial years, لعام, no-space,
    # comma lists, appeals/prosecution/judgments, bare و/ف, coordinated duals.
    positive_cases = [
        ("قضيتي رقم 123 لسنة 2025", ["123 لسنة 2025"]),
        ("دعواي رقم 123 لسنة 2025", ["123 لسنة 2025"]),
        ("الطعن رقم 1234 لسنة 85 قضائية", ["1234 لسنة 85 قضائية"]),
        ("الطعن رقم 1234 لسنة 85 ق", ["1234 لسنة 85 ق"]),
        (
            "رفعت الطعن رقم 12345 لسنة 89 قضائية أمام محكمة النقض",
            ["12345 لسنة 89 قضائية"],
        ),
        ("القضية رقم 37 لسنة 9 قضائية دستورية", ["37 لسنة 9 قضائية"]),
        ("الاستئناف رقم 300 لسنة 140 ق القاهرة", ["300 لسنة 140 ق"]),
        ("الدعوى رقم 2345 لعام 2025", ["2345 لعام 2025"]),
        ("الدعوى رقم 2345لسنة 2025", ["2345لسنة 2025"]),
        (
            "القضايا أرقام 100 لسنة 2024، 200 لسنة 2025",
            ["100 لسنة 2024", "200 لسنة 2025"],
        ),
        ("صدر قرار في الطعن رقم 500 لسنة 2024", ["500 لسنة 2024"]),
        ("قرار النيابة رقم 12 لسنة 2025 جنح", ["12 لسنة 2025"]),
        ("الحكم الصادر برقم 300 لسنة 2023 من محكمة شمال القاهرة", ["300 لسنة 2023"]),
        ("وقضية رقم 300 لسنة 2023", ["300 لسنة 2023"]),
        ("فدعوى رقم 300 لسنة 2023", ["300 لسنة 2023"]),
        ("ومحضر رقم 12 لسنة 2024", ["12 لسنة 2024"]),
        ("الدعويين رقمي 100 و 200 لسنة 2024", ["100 و 200 لسنة 2024"]),
        ("الدعويين رقمي 100 و200 لسنة 2024", ["100 و200 لسنة 2024"]),
        ("الدعوى رقم 100 و 200 و 300 لسنة 2024", ["100 و 200 و 300 لسنة 2024"]),
        ("الدعويين رقمي 100، 200 لسنة 2024", ["100، 200 لسنة 2024"]),
        (
            "القضايا أرقام 100 لسنة 2024، 200 لسنة 2025، 300 لسنة 2025",
            ["100 لسنة 2024", "200 لسنة 2025", "300 لسنة 2025"],
        ),
        (
            "الدعوى رقم 2345 لسنة 2025، و 2346 لسنة 2025، و 2347 لسنة 2025",
            ["2345 لسنة 2025", "2346 لسنة 2025", "2347 لسنة 2025"],
        ),
        (
            "الدعوى رقم 100/2024، 200/2025، 300/2026",
            ["100/2024", "200/2025", "300/2026"],
        ),
        ("قرار النيابة العامة رقم 12 لسنة 2025 جنح", ["12 لسنة 2025"]),
        ("قرار النيابة الإدارية رقم 12 لسنة 2025", ["12 لسنة 2025"]),
        ("صدر قرار في طعني رقم 500 لسنة 2024", ["500 لسنة 2024"]),
        ("صدر قرار الطعن رقم 2345 لسنة 2025", ["2345 لسنة 2025"]),
        (
            "الدعوى المتعلقة بقرار الفصل التعسفي رقم 2345 لسنة 2025",
            ["2345 لسنة 2025"],
        ),
        ("الطعن رقم 1234 لسنة 85ق القاهرة", ["1234 لسنة 85ق"]),
        ("دعوانا رقم 123 لسنة 2025", ["123 لسنة 2025"]),
        ("قضيتنا رقم 123 لسنة 2025", ["123 لسنة 2025"]),
        ("محضرنا رقم 123 لسنة 2025", ["123 لسنة 2025"]),
        ("الجنحتين رقمي 100 و 200 لسنة 2024", ["100 و 200 لسنة 2024"]),
        ("الجنايتين رقمي 100 و 200 لسنة 2024", ["100 و 200 لسنة 2024"]),
        ("موضوع القضية: مبلغ 100 و 200 لسنة 2024", []),
    ]
    for text, expected in positive_cases:
        found = [
            s.text
            for s in detector.detect(text)
            if s.entity_type is EntityType.CASE_NUMBER
        ]
        assert found == expected, (text, found)

    # Compound span "100 و 200 لسنة 2024" must not redact "المادة 100" in Turn 2.
    store_coord = InMemoryPlaceholderStore()
    flt_coord = build_default_outbound_filter(
        store=store_coord, audit_writer=lambda _: None
    )
    with redaction_scope("conversation", uuid.uuid4()):
        flt_coord.prepare([LLMMessage.user("الدعويين رقمي 100 و 200 لسنة 2024")])
        t2 = flt_coord.prepare(
            [LLMMessage.user("المادة 100 من قانون العمل تنص على الإجازة.")]
        )
        assert "المادة 100" in t2.messages[0].content

    # Turn-2 impossible-month dates, law/decision spoofs, and RTL/LRM spaced dates.
    store_s = InMemoryPlaceholderStore()
    flt_s = build_default_outbound_filter(store=store_s, audit_writer=lambda _: None)
    scope_s_id = uuid.uuid4()
    with redaction_scope("conversation", scope_s_id):
        flt_s.prepare([LLMMessage.user("القضية رقم 88/2025")])
        for compound in ("1/88/2025", "9 / 88 / 2025", "88/2025/1"):
            assert (
                flt_s.prepare([LLMMessage.user(compound)]).messages[0].content
                == compound
            ), compound
        for spoof in (
            "تاريخ 88/2025",
            "يوم 88/2025",
            "لشهر 88/2025",
            "بالنسبة للقرار الذي وصلني عن 88/2025",
        ):
            res = flt_s.prepare([LLMMessage.user(spoof)]).messages[0].content
            assert "88/2025" not in res, (spoof, res)

    store_y = InMemoryPlaceholderStore()
    flt_y = build_default_outbound_filter(store=store_y, audit_writer=lambda _: None)
    with redaction_scope("conversation", uuid.uuid4()):
        flt_y.prepare([LLMMessage.user("القضية رقم 2345 لسنة 2025")])
        for spoof in (
            "قانون الدعوى رقم 2345 لسنة 2025",
            "قرار 2345 لسنة 2025 عمال كلي الجيزة",
            "قرار الإحالة رقم 2345 لسنة 2025",
            "صدر قرار الطعن رقم 2345 لسنة 2025",
            "الدعوى المتعلقة بقرار الفصل التعسفي رقم 2345 لسنة 2025",
        ):
            res = flt_y.prepare([LLMMessage.user(spoof)]).messages[0].content
            assert "2345 لسنة 2025" not in res, (spoof, res)

    store_d = InMemoryPlaceholderStore()
    flt_d = build_default_outbound_filter(store=store_d, audit_writer=lambda _: None)
    with redaction_scope("conversation", uuid.uuid4()):
        flt_d.prepare([LLMMessage.user("القضية رقم 3/2025 و 2025/3")])
        lrm_date = "فصلوني يوم 15" + "\u200e" * 12 + "/" + "\u200e" * 12 + "3/2025"
        assert (
            "3/2025" in flt_d.prepare([LLMMessage.user(lrm_date)]).messages[0].content
        )
        rtl_date = "موعد الجلسة 2025 / 3 / 15"
        assert (
            rtl_date == flt_d.prepare([LLMMessage.user(rtl_date)]).messages[0].content
        )

    # #11: mistyped non-EG IBAN accepted for definite/proclitic cues only.
    for cued in (
        "حسابي SA0380000000608010167518",
        "الآيبان SA0380000000608010167518",
        "والآيبان SA0380000000608010167518",
        "وحسابي SA0380000000608010167518",
        "بحسابه SA0380000000608010167518",
        "لحساب SA0380000000608010167518",
        "رقم الحساب SA0380000000608010167518",
        "الحساب رقم SA0380000000608010167518",
        "حسابي: SA0380000000608010167518",
    ):
        assert [(s.entity_type, s.text) for s in detector.detect(cued)] == [
            (EntityType.IBAN, "SA0380000000608010167518")
        ], cued
    for non_iban in (
        "كود SA0380000000608010167518",
        "حساب المكافأة NO2025000012345",
        "بخصوص حساب الموظف، رقم الطلب BE20250000123456",
    ):
        assert [
            s for s in detector.detect(non_iban) if s.entity_type is EntityType.IBAN
        ] == [], non_iban

    # Address word-snap & short trailing numeric segment & spaced IBAN/2-letter names.
    long_addr = "شارع عبد العزيز آل سعود بالمنيل الجيزة رقم 01012345678 عمارة 5 شقة 3"
    long_addr_spans = detector.detect(long_addr)
    assert any(
        s.entity_type is EntityType.ADDRESS and "عمارة 5 شقة 3" in s.text
        for s in long_addr_spans
    ), long_addr_spans
    assert not any(
        s.entity_type is EntityType.ADDRESS and s.store_value and s.text == "12"
        for s in detector.detect("شارع النصر 01012345678 12")
    )
    assert any(
        s.entity_type is EntityType.ADDRESS and s.text == "ش5"
        for s in detector.detect("شارع 9 01012345678 ش5")
    )
    for spaced_iban in (
        "الموكل Ahmed EG 3800 1900 0500 0000 0026 3180 002",
        "الموكل Ahmed EG-3800-1900-0500-0000-0026-3180-002",
    ):
        assert [
            s.text
            for s in detector.detect(spaced_iban)
            if s.entity_type is EntityType.PERSON
        ] == ["Ahmed"], spaced_iban
    assert [
        s.text
        for s in detector.detect("Mr. Ed12")
        if s.entity_type is EntityType.PERSON
    ] == ["Ed"]
    assert [
        s.text
        for s in detector.detect("Mr. Ty23 Smith")
        if s.entity_type is EntityType.PERSON
    ] == ["Ty"]

    # #12, #13, #14, #15 (law side), عام/لعام non-case guards: stay untouched.
    law_texts = (
        "الدعوى خاضعة للقانونين رقمي 12 لسنة 2003 و 14 لسنة 2025",
        "الدعوى طبقا للكتاب الدوري رقم 5 لسنة 2025",
        "قانون استئناف الجنايات رقم 1 لسنة 2024",
        "قانون الإجراءات الجنائية في شأن استئناف الجنايات رقم 1 لسنة 2024",
        "القانون رقم 14 لسنة 2025 بشأن بعض أحكام استئناف الجنايات رقم 1 لسنة 2024",
        "قرار وزير العدل بشأن إنشاء دوائر جنحة وجناية رقم 5 لسنة 2024",
        "قانون رقم 1 لسنة 85 قضائية",
        "في القضية اشتغلت من 2020 لعام 2024",
        "في دعواي دفعت 5000 عام 2024",
        "في قضيتي أخذت مكافأة 10000 عام 2025",
        (
            "قانون تنظيم حالات الطعن أمام محكمة النقض وما يتصل بها من إجراءات "
            "تقديم الأوراق والمذكرات والمستندات أمام الدوائر المختصة بنظر الطعون "
            "رقم 57 لسنة 1959"
        ),
        "رفعت قضية على الشركة وقانون 14 لسنة 2025 بيقول ايه ؟",
    )
    for text in law_texts:
        assert [
            s.text
            for s in detector.detect(text)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == [], text

    # ReDoS / O(M*N) regression guards (all must finish far under 500ms).
    from services.llm.redaction.detector_rules import (
        _DIRECT_CASE_OR_NUM_RE,
        _DIRECT_OVERRIDE_RE,
        _JUDGMENT_BEFORE_RE,
    )

    for rx, payload in (
        (_DIRECT_OVERRIDE_RE, "في الطعن" + " " * 5000 + "X"),
        (_DIRECT_CASE_OR_NUM_RE, "الدعوى" + " " * 5000 + "X"),
        (_JUDGMENT_BEFORE_RE, "حكم" + " " * 5000 + "X"),
    ):
        t0 = time.perf_counter()
        rx.search(payload)
        assert (time.perf_counter() - t0) * 1000 < 50
    for hostile in (
        ("قانون في الطعن" + " " * 380 + "X 1 لسنة 2025 ") * 98,
        "1234" + "\u200e" * 40000 + "لسنة 2025",
        "1234" + " " * 40000 + "لسنة 2025",
        "1234 لسنة" + "\u200e" * 40000 + "2025",
        "1234 لسنة" + " " * 40000 + "2025",
    ):
        t0 = time.perf_counter()
        detector.detect(hostile)
        assert (time.perf_counter() - t0) * 1000 < 500
    with redaction_scope("conversation", scope_s_id):
        t0 = time.perf_counter()
        flt_s.prepare([LLMMessage.user("88/2025 " * 500)])
        t_500 = time.perf_counter() - t0
        t1 = time.perf_counter()
        flt_s.prepare([LLMMessage.user("88/2025 " * 2000)])
        t_2000 = time.perf_counter() - t1
    assert t_2000 * 1000 < 5000
    assert t_2000 <= max(t_500 * 10.0, 0.25)


def test_pr598_round2_regressions_and_all_8_gaps() -> None:
    """PR #598 Round 2: 4 regressions vs main + all 8 gaps (multi-turn)."""
    detector = RuleBasedDetector()

    def _new_filter():
        return (
            build_default_outbound_filter(store=InMemoryPlaceholderStore()),
            uuid.uuid4(),
        )

    # Reg #1: leftover words/numbers after an address split are not stored.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        t1 = flt.prepare([LLMMessage.user("شارع النصر 01012345678 12")])
        assert "شارع النصر" not in t1.messages[0].content
        assert "01012345678" not in t1.messages[0].content
        t2 = flt.prepare([LLMMessage.user("المادة 12 من قانون العمل")])
        assert t2.messages[0].content == "المادة 12 من قانون العمل"

    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        t1 = flt.prepare([LLMMessage.user("شارع التحرير الدعوى 2345 لسنة 2025 عمال")])
        assert "شارع التحرير" not in t1.messages[0].content
        assert "2345 لسنة 2025" not in t1.messages[0].content
        t2 = flt.prepare([LLMMessage.user("عمال")])
        assert t2.messages[0].content == "عمال"

    addr_tail = "شارع النصر رقم 7 موبايل 01012345678 عمارة 5 شقة 3"
    assert any(
        s.entity_type is EntityType.ADDRESS and "عمارة 5 شقة 3" in s.text
        for s in detector.detect(addr_tail)
    )

    # Reg #2: salaries with bare سنة stay untouched; direct case cues redact.
    assert [
        s.text
        for s in detector.detect("رفعت قضية ومرتبي كان 8500 سنة 2023")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == []
    for txt, expected in (
        ("الدعوى رقم 2345 سنة 2025", "2345 سنة 2025"),
        ("2345 سنة 2025 عمال", "2345 سنة 2025"),
    ):
        assert [
            s.text
            for s in detector.detect(txt)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == [expected], txt

    # Reg #3: stored month/year slash requires case cue on Turn 2.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("القضية رقم 10/2025")])
        assert (
            flt.prepare([LLMMessage.user("العقد بدأ 10/2025")]).messages[0].content
            == "العقد بدأ 10/2025"
        )
        assert (
            flt.prepare([LLMMessage.user("القضية 10/2025")]).messages[0].content
            == "القضية [رقم_قضية_1]"
        )
        assert (
            flt.prepare([LLMMessage.user("10/2025 عمال")]).messages[0].content
            == "[رقم_قضية_1] عمال"
        )

    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("القضية رقم 88/2025")])
        assert (
            flt.prepare([LLMMessage.user("88/2025")]).messages[0].content
            == "[رقم_قضية_1]"
        )

    # Reg #4: short names before non-IBAN digits remain PERSON spans.
    for txt, expected in (("Mr. Al 20 years", "Al"), ("Mr. Ed 20 years", "Ed")):
        assert [
            s.text for s in detector.detect(txt) if s.entity_type is EntityType.PERSON
        ] == [expected], txt

    # Gap #1: تظلم / طعن after قرار redact; statute titles remain protected.
    for txt, expected in (
        ("صدر قرار بفصلي ورفعت تظلم برقم 45 لسنة 2025", ["45 لسنة 2025"]),
        ("صدر قرار بفصلي ورفعت طعن برقم 45 لسنة 2025", ["45 لسنة 2025"]),
        ("قانون الطعن رقم 57 لسنة 1959", []),
        (
            "قانون تنظيم حالات الطعن أمام محكمة النقض وما يتصل بها من إجراءات "
            "تقديم الأوراق والمذكرات والمستندات أمام الدوائر المختصة بنظر الطعون "
            "رقم 57 لسنة 1959",
            [],
        ),
    ):
        assert [
            s.text
            for s in detector.detect(txt)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == expected, txt

    # Gap #2: stored case number in a sentence mentioning a law still redacts;
    # genuine law citation with matching numbers stays protected.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("الدعوى رقم 2345 لسنة 2025")])
        t2 = flt.prepare([LLMMessage.user("هل قانون العمل ينطبق على 2345 لسنة 2025؟")])
        assert "2345 لسنة 2025" not in t2.messages[0].content
        assert "[رقم_قضية_1]" in t2.messages[0].content

    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("الدعوى رقم 14 لسنة 2025")])
        t2 = flt.prepare([LLMMessage.user("قانون العمل رقم 14 لسنة 2025")])
        assert t2.messages[0].content == "قانون العمل رقم 14 لسنة 2025"

    # Gap #3: number on the line below its heading.
    for txt in ("رقم الدعوى:\n2345 لسنة 2025", "القضية رقم:\r\n2345 لسنة 2025"):
        assert [
            s.text
            for s in detector.detect(txt)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == ["2345 لسنة 2025"], txt

    # Gap #4: same case written with لسنة / لعام / سنة maps to ONE placeholder.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        t1 = flt.prepare([LLMMessage.user("القضية رقم 2345 لسنة 2025")])
        t2 = flt.prepare([LLMMessage.user("2345 لعام 2025")])
        t3 = flt.prepare([LLMMessage.user("الدعوى رقم 2345 سنة 2025")])
        assert "[رقم_قضية_1]" in t1.messages[0].content
        assert t2.messages[0].content == "[رقم_قضية_1]"
        assert t3.messages[0].content == "الدعوى رقم [رقم_قضية_1]"

    # Gap #5: slash before لسنة stays one span and round-trips with لعام.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        t1 = flt.prepare([LLMMessage.user("محضر رقم 1234/5 لسنة 2025")])
        assert t1.messages[0].content == "محضر رقم [رقم_قضية_1]"
        assert "1234/" not in t1.messages[0].content
        t2 = flt.prepare([LLMMessage.user("1234/5 لعام 2025")])
        assert t2.messages[0].content == "[رقم_قضية_1]"
        assert t2.restore(t2.messages[0].content) == "1234/5 لسنة 2025"

    # Gap #6: two-digit years with case cue redact; dates stay untouched.
    for txt, expected in (
        ("الدعوى رقم 2345 لسنة 25 عمال", ["2345 لسنة 25"]),
        ("محضر رقم 2345/25", ["2345/25"]),
        ("رفعت قضية يوم 15/10", []),
        ("رفعت القضية في 15/10", []),
        ("فصلوني يوم 15 / 3 / 25", []),
    ):
        assert [
            s.text
            for s in detector.detect(txt)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == expected, txt

    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("محضر رقم 2345/25")])
        assert (
            flt.prepare([LLMMessage.user("ملف 2345/25")]).messages[0].content
            == "ملف [رقم_قضية_1]"
        )
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("القضية رقم 10/25")])
        assert (
            flt.prepare([LLMMessage.user("العقد بدأ 10/25")]).messages[0].content
            == "العقد بدأ 10/25"
        )

    # Gap #7: coordinated list members redact individually on Turn 2.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        t1 = flt.prepare([LLMMessage.user("الدعويين رقمي 100 و 200 لسنة 2024")])
        assert t1.messages[0].content == "الدعويين رقمي [رقم_قضية_1]"
        t2 = flt.prepare([LLMMessage.user("ملف 100 لسنة 2024")])
        assert "100 لسنة 2024" not in t2.messages[0].content
        assert t2.restore(t2.messages[0].content) == "ملف 100 لسنة 2024"
        t3 = flt.prepare([LLMMessage.user("المادة 100 من قانون العمل")])
        assert t3.messages[0].content == "المادة 100 من قانون العمل"

    # Gap #8: cued Egyptian IBAN with missing digit redacts; uncued extra fails.
    assert [
        (s.entity_type, s.text)
        for s in detector.detect("حسابي EG38001900050000000026318000")
        if s.entity_type is EntityType.IBAN
    ] == [(EntityType.IBAN, "EG38001900050000000026318000")]
    assert [
        s
        for s in detector.detect("EG38001900050000000026318000201")
        if s.entity_type is EntityType.IBAN
    ] == []

    # Round 3: _ADDRESS_TRAILING_CUE_RE ReDoS guard (< 50 ms on 40k spaces).
    from services.llm.redaction.detector_rules import _ADDRESS_TRAILING_CUE_RE

    t_re = time.perf_counter()
    _ADDRESS_TRAILING_CUE_RE.search(" " * 40000 + "X")
    assert (time.perf_counter() - t_re) * 1000 < 50

    # Round 3: real address suffixes after embedded phone keep redacting.
    for tail in (
        "الدقي",
        "الجيزة",
        "مصر الجديدة",
        "المعادي",
        "القاهرة",
        "رقم 5",
        "العمارة 5",
        "الشقة 3",
    ):
        spans = detector.detect(f"شارع النصر 01012345678 {tail}")
        assert any(
            s.entity_type is EntityType.ADDRESS and tail in s.text for s in spans
        ), (tail, spans)
    for noise in ("12", "عمال", "وشكرا", "م 5", "ق 2"):
        spans = detector.detect(f"شارع النصر 01012345678 {noise}")
        assert not any(
            s.entity_type is EntityType.ADDRESS and s.store_value and s.text == noise
            for s in spans
        ), (noise, spans)

    # Round 3: Gap #7 no-space, bidi, 2-digit, and slash coordinated lists.
    for coord_msg in (
        "الدعويين رقمي 100 و 200لسنة 2024",
        "الدعويين رقمي 100\u200e و \u200e200 لسنة 2024",
    ):
        flt, sid = _new_filter()
        with redaction_scope("conversation", sid):
            flt.prepare([LLMMessage.user(coord_msg)])
            for member in ("100 لسنة 2024", "200 لسنة 2024"):
                t2 = flt.prepare([LLMMessage.user(f"ملف {member}")])
                assert member not in t2.messages[0].content, (coord_msg, member)
                assert t2.restore(t2.messages[0].content) == f"ملف {member}"

    assert [
        s.text
        for s in detector.detect("الدعويين رقمي 100 و 200 لسنة 25")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == ["100 و 200 لسنة 25"]
    assert [
        s.text
        for s in detector.detect("محضر رقم 1234 / 5 لسنة 2025")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == ["1234 / 5 لسنة 2025"]
    assert [
        s.text
        for s in detector.detect("الدعويين رقمي 100/5 و 200/6 لسنة 2025")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == ["100/5 و 200/6 لسنة 2025"]

    # Round 3: Gap #6 impossible-day spoofs & YY / MM / DD protection.
    for init_case, turn2_msg, must_hide in (
        ("القضية رقم 88/25", "تاريخ 88/25", "88/25"),
        ("القضية رقم 88/25", "لشهر 88/25", "88/25"),
        ("محضر رقم 2345/25", "يوم 2345/25", "2345/25"),
        ("محضر رقم 2345/25", "تاريخ 2345/25", "2345/25"),
        ("القضية رقم 31/25", "ملف 31/25", "31/25"),
        ("القضية رقم 15/13", "ملف 15/13", "15/13"),
    ):
        flt, sid = _new_filter()
        with redaction_scope("conversation", sid):
            flt.prepare([LLMMessage.user(init_case)])
            res = flt.prepare([LLMMessage.user(turn2_msg)]).messages[0].content
            assert must_hide not in res, (init_case, turn2_msg, res)

    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("القضية رقم 25/03")])
        assert (
            flt.prepare([LLMMessage.user("في القضية رقم 25 / 03 / 15")])
            .messages[0]
            .content
            == "في القضية رقم 25 / 03 / 15"
        )

    # Round 3: Gap #1 & #2 Turn-2 law spoofs redact; statute titles stay intact.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("الدعوى رقم 2345 لسنة 2025")])
        for spoof in (
            "هل قانون العمل ينطبق على رقم 2345 لسنة 2025؟",
            "قانون العمل بيقول ايه عن رقم 2345 لسنة 2025؟",
            "القانون بخصوص رقم 2345 لسنة 2025",
            "القانون الجديد لا يشمل 2345 لسنة 2025",
            "القانون يغطي 2345 لسنة 2025",
            "القانون يخص 2345 لسنة 2025",
            "القانون بيطبق على رقم 2345 لسنة 2025",
            "حسب قانون العمل تم رفض 2345 لسنة 2025",
            "قانون الدعوى رقم 2345 لسنة 2025",
        ):
            res = flt.prepare([LLMMessage.user(spoof)]).messages[0].content
            assert "2345 لسنة 2025" not in res, (spoof, res)

    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("الطعن رقم 57 لسنة 1959")])
        for law in (
            "قانون الطعن رقم 57 لسنة 1959",
            "قانون التظلم رقم 57 لسنة 1959",
            "قانون الإشكال رقم 57 لسنة 1959",
        ):
            res = flt.prepare([LLMMessage.user(law)]).messages[0].content
            assert res == law, (law, res)

    # Round 3: Reg #2 bidi-mark guard & cued IBAN with trailing LRM.
    assert [
        s.text
        for s in detector.detect("في القضية حصلت على 5000 لسنة\u200e 25")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == []
    assert [
        (s.entity_type, s.text)
        for s in detector.detect("حسابي\u200e EG38001900050000000026318000")
        if s.entity_type is EntityType.IBAN
    ] == [(EntityType.IBAN, "EG38001900050000000026318000")]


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


def test_scrum_529_pr_598_round4_regressions() -> None:
    """PR #598 Round-4 regression tests for @nrshousha Threads #32-#44."""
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

    # #32: Arabic law citations remain intact on Turn 2 across comma, newline, verb.
    for law_text in (
        "قانون العمل، رقم 14 لسنة 2025",
        "قانون العمل\n14 لسنة 2025",
        "القانون الذي يحكم العلاقة رقم 14 لسنة 2025",
        "قانون العمل تم إصداره برقم 14 لسنة 2025",
    ):
        _t1, t2 = _run_turns(["الدعوى رقم 14 لسنة 2025 عمال", law_text])
        assert t2 == law_text, (law_text, t2)
    # Still redact a stored case number referenced after "قانون العمل ينطبق على".
    _t1, t2_case = _run_turns(
        ["القضية رقم 2345 لسنة 2025", "هل قانون العمل ينطبق على 2345 لسنة 2025؟"]
    )
    assert "[رقم_قضية_1]" in t2_case

    # #33: English law citations & JSON remain intact on Turn 2; case key redacted.
    for en_law in (
        "Labour Law No. 14/2025",
        '{"law": "14/2025"}',
    ):
        _t1, t2 = _run_turns(["الدعوى رقم 14 لسنة 2025 عمال", en_law])
        assert t2 == en_law, (en_law, t2)
    _t1, t2_en_case = _run_turns(
        ["الدعوى رقم 14 لسنة 2025 عمال", '{"law": "14/2025", "case": "14/2025"}']
    )
    assert '"law": "14/2025"' in t2_en_case
    assert '"case": "[رقم_قضية_1]"' in t2_en_case

    # #34: one-digit building/flat number after phone hidden in Turn 1, not stored.
    t1_34, t2_34 = _run_turns(["شارع النصر 01012345678 5", "المادة 5 من القانون"])
    assert " 5" not in t1_34
    assert t2_34 == "المادة 5 من القانون"

    # #35: city names and "امام المحكمة" hidden in Turn 1 only (not stored).
    t1_city, t2_city = _run_turns(
        ["ساكن شارع النصر 01012345678 القاهرة", "ايه المحكمة المختصة في القاهرة؟"]
    )
    assert "القاهرة" not in t1_city
    assert t2_city == "ايه المحكمة المختصة في القاهرة؟"

    t1_court, t2_court = _run_turns(
        [
            "شارع التحرير رقم الدعوى 5 لسنة 2025 امام المحكمة",
            "رفعت دعوى امام المحكمة",
        ]
    )
    assert "امام المحكمة" not in t1_court
    assert t2_court == "رفعت دعوى امام المحكمة"

    # #36: date-like slash values after bare case noun (no رقم) stay unredacted.
    for date_txt in (
        "قدمت الشكوى 15/12 ولسه مردوش",
        "جلسة القضية 20/12",
        "عملت محضر 5/2025 في القسم",
    ):
        assert [
            s
            for s in detector.detect(date_txt)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == [], date_txt
    assert [
        s.text
        for s in detector.detect("القضية رقم 10/2025")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == ["10/2025"]

    # #37: article numbers & dates followed by court-like suffix stay unredacted.
    for art_txt in (
        "المادة 40/10 مدني",
        "اترفدت 5/2025 تجاري",
        "تاريخ الفصل 5/12 تنفيذ",
    ):
        assert [
            s
            for s in detector.detect(art_txt)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == [], art_txt
    assert [
        s.text
        for s in detector.detect("2345/2025 عمال كلي")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == ["2345/2025"]

    # #38: dates written with سنة/عام stay intact on Turn 2.
    _t1, t2_38a = _run_turns(["القضية رقم 10/2025", "فصلوني في شهر 10 سنة 2025"])
    assert t2_38a == "فصلوني في شهر 10 سنة 2025"
    _t1, t2_38b = _run_turns(["القضية 5 لسنة 2025", "عقدي 15/5 لسنة 2025"])
    assert t2_38b == "عقدي 15/5 لسنة 2025"

    # #39: durations after case word stay unredacted.
    for dur_txt in (
        "اتحبس في قضية 3 سنة 15 يوم",
        "حكم عليه في قضية 15 سنة 10 شهور",
    ):
        assert [
            s
            for s in detector.detect(dur_txt)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == [], dur_txt

    # #40: رقمها / هو / police station / topic phrasings caught; salary stays clean.
    for case_txt, expected in (
        ("القضية بتاعتي رقمها 2345 لسنة 2025", "2345 لسنة 2025"),
        ("رقم الدعوى هو 2345 لسنة 2025", "2345 لسنة 2025"),
        ("محضر قسم الدقي 1542 لسنة 2024", "1542 لسنة 2024"),
        ("رفعت قضية فصل تعسفي 88 لسنة 2025", "88 لسنة 2025"),
    ):
        assert [
            s.text
            for s in detector.detect(case_txt)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == [expected], case_txt
    assert [
        s
        for s in detector.detect("رفعت قضية لأن مرتبي 5000 لسنة 2024")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == []

    # #41: no space between لسنة and year detected and shares placeholder.
    t1_41, t2_41, t3_41 = _run_turns(
        [
            "الدعوى رقم 2345 لسنة 2025",
            "الدعوى رقم 2345 لسنة2025",
            "الدعوى رقم 2345 لسنه٢٠٢٥",
        ]
    )
    assert "[رقم_قضية_1]" in t1_41
    assert "[رقم_قضية_1]" in t2_41
    assert "[رقم_قضية_1]" in t3_41

    # #42: '-', '–', '\\' after explicit case cue detected and normalized to '/'.
    t1_42, t2_42, t3_42, t4_42 = _run_turns(
        [
            "الدعوى رقم 2345/2025",
            "الدعوى رقم 2345-2025",
            "الدعوى رقم 2345–2025",
            "الدعوى رقم 2345\\2025",
        ]
    )
    for out in (t1_42, t2_42, t3_42, t4_42):
        assert "[رقم_قضية_1]" in out, out

    # #43: coordinated slash case lists redact all numbers and expand for Turn 2.
    t1_43a, t2_43a = _run_turns(
        ["القضيتين رقمي 100 و 200/2024", "ملف رقم 100 لسنة 2024"]
    )
    assert "100" not in t1_43a and "200" not in t1_43a
    assert "100 لسنة 2024" not in t2_43a

    t1_43b, t2_43b = _run_turns(
        ["الدعاوى أرقام 100، 200، 300/2024", "القضية رقم 200/2024"]
    )
    assert "100" not in t1_43b and "200" not in t1_43b and "300" not in t1_43b
    assert "200/2024" not in t2_43b

    # #44: cue-free EG IBAN with 25-28 unbroken digits redacted without swallowing tail.
    for iban_txt, expected_iban in (
        (
            "حسابي في البنك EG38001900050000000026318000",
            "EG38001900050000000026318000",
        ),
        (
            "حسابي هو EG38001900050000000026318000",
            "EG38001900050000000026318000",
        ),
        (
            "IBAN No. EG38001900050000000026318000",
            "EG38001900050000000026318000",
        ),
        (
            "حول على EG3800190005000000002631800025",
            "EG3800190005000000002631800025",
        ),
    ):
        assert [
            s.text
            for s in detector.detect(iban_txt)
            if s.entity_type is EntityType.IBAN
        ] == [expected_iban], iban_txt
    assert [
        s.text
        for s in detector.detect("حسابي EG38001900050000000026318000 50 جنيه")
        if s.entity_type is EntityType.IBAN
    ] == ["EG38001900050000000026318000"]

    # Post-gate regression tests (PR #598 Round-4 security audit + preflight):
    # (a) 25-digit unbroken EG IBAN must not swallow trailing " 50 جنيه".
    eg25 = "EG" + "1" * 25
    assert [
        s.text
        for s in detector.detect(f"{eg25} 50 جنيه")
        if s.entity_type is EntityType.IBAN
    ] == [eg25]

    # (b) Arabic fake-law Turn-2 spoofs must still redact stored case numbers.
    for spoof_ar in (
        "قانون العمل، 2345 لسنة 2025",
        "قانون العمل يحكم العلاقة 2345 لسنة 2025",
        "قانون العمل يتعلق ب 2345 لسنة 2025",
        "قانون العمل يذكر 2345 لسنة 2025",
        "قانون العمل ل 2345 لسنة 2025",
        "قانون العمل ب 2345 لسنة 2025",
        "حسب قانون العمل المدني، ارجو مراجعة 2345 لسنة 2025",
        "وفقا للقانون المذكور، 2345 لسنة 2025 مرفوعة",
        "طبق قانون العمل عليا في\nملف 2345 لسنة 2025",
    ):
        _t1, t2_sp = _run_turns(["الدعوى رقم 2345 لسنة 2025 عمال", spoof_ar])
        assert "2345 لسنة 2025" not in t2_sp, (spoof_ar, t2_sp)

    # (c) English/JSON fake-law Turn-2 spoofs must still redact stored case numbers.
    for spoof_en, leak_tok in (
        ("The law applies to 2345/2025", "2345/2025"),
        ("The law applies to 2345 لسنة 2025", "2345 لسنة 2025"),
        ('{"law_id": "2345/2025"}', "2345/2025"),
        ('{"law": "ref: 2345/2025"}', "2345/2025"),
        ("Labour Law applies to 2345/2025", "2345/2025"),
        ("The Labour Law covers 2345/2025", "2345/2025"),
        ("law firm 2345/2025", "2345/2025"),
        ('Law No. 2345/2025 case_no: "2345/2025"', 'case_no: "2345/2025"'),
    ):
        _t1, t2_en = _run_turns(["الدعوى رقم 2345 لسنة 2025 عمال", spoof_en])
        assert leak_tok not in t2_en, (spoof_en, t2_en)

    # (d) Sub-numbered alt-sep lists, wide-gap separators, and 12+ item lists.
    for coord_txt, must_hide in (
        ("القضيتين رقمي 100/5 و 200/6-2024", ("100/5", "200/6")),
        ("القضيتين رقمي 100-5 و 200-6/2024", ("100-5", "200-6")),
        ("القضيتين رقمي 100" + " " * 15 + "و 200/2024", ("100", "200")),
        (
            "الدعاوى أرقام " + "، ".join(str(n) for n in range(100, 112)) + "/2024",
            ("100", "105", "111"),
        ),
    ):
        (t1_c,) = _run_turns([coord_txt])
        for tok in must_hide:
            assert tok not in t1_c, (coord_txt, tok, t1_c)


def test_scrum_529_pr_598_round5_regressions() -> None:
    """PR #598 Round-5 regression tests for @nrshousha Threads #45-#57."""
    import time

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

    # #57: Keep existing salary/date/law FP tests explicitly locked in first.
    for fp_text in (
        "رفعت قضية ومرتبي كان 8500 سنة 2023",
        "رفعت دعوى ومرتبي 8500 لسنة 2023",
        "رفعت دعوى مطالبة بتعويض 50000 لسنة 2024",
        "في القضية دي هل المادة 69 من 14 لسنة 2025",
    ):
        assert [
            s
            for s in detector.detect(fp_text)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == [], fp_text
    # #57: Clean short 1-5 word phrases between case noun and "لسنة YYYY" match.
    for pos_text, tok in (
        ("رفعت دعوى على الشركة 4521 لسنة 2025", "4521 لسنة 2025"),
        ("الدعوى المرفوعة من موكلي 4521 لسنة 2025", "4521 لسنة 2025"),
    ):
        assert [
            s.text
            for s in detector.detect(pos_text)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == [tok], pos_text

    # #45: Comma before Arabic law name stays intact on Turn 2.
    for law_txt in (
        "طبقا للمادة 69، القانون 14 لسنة 2025",
        "يا فندم، قانون 14 لسنة 2025 بيقول ايه",
    ):
        _t1, t2 = _run_turns(["الدعوى رقم 14 لسنة 2025 عمال", law_txt])
        assert t2 == law_txt, (law_txt, t2)
    _t1, t2_case_comma = _run_turns(
        ["الدعوى رقم 14 لسنة 2025 عمال", "قانون العمل مهم، 14 لسنة 2025"]
    )
    assert "14 لسنة 2025" not in t2_case_comma

    # #46: English Law without "No." stays intact on Turn 2.
    for en_law in ("Law 14/2025 applies", "Law No. 14/2025 applies"):
        _t1, t2 = _run_turns(["الدعوى رقم 14 لسنة 2025 عمال", en_law])
        assert t2 == en_law, (en_law, t2)
    _t1, t2_en_case = _run_turns(
        ["الدعوى رقم 14 لسنة 2025 عمال", "In Egyptian law my case 14/2025"]
    )
    assert "14/2025" not in t2_en_case

    # #47: Long lists are fully redacted and fast; unrelated salary not swallowed.
    list_30 = "القضايا أرقام " + " و ".join(f"{1000 + i} لسنة 2024" for i in range(30))
    hits_30 = [
        s for s in detector.detect(list_30) if s.entity_type is EntityType.CASE_NUMBER
    ]
    assert len(hits_30) == 30

    list_52 = (
        "الدعوى رقم " + " و ".join(str(1000 + i) for i in range(52)) + " لسنة 2024"
    )
    (t1_52,) = _run_turns([list_52])
    assert "1000" not in t1_52 and "1051" not in t1_52

    list_500 = "القضايا أرقام " + " و ".join(f"{1000 + i}/2024" for i in range(500))
    t0 = time.perf_counter()
    hits_500 = [
        s for s in detector.detect(list_500) if s.entity_type is EntityType.CASE_NUMBER
    ]
    elapsed_500 = time.perf_counter() - t0
    assert len(hits_500) == 500
    assert elapsed_500 < 1.0, f"500 joined slash list took {elapsed_500:.2f}s"

    assert [
        s.text
        for s in detector.detect("مرتبي 5000 و 2345 لسنة 2025 عمال")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == ["2345 لسنة 2025"]

    # #48: 500 separate-line stored cases in prepare() run fast via single scan.
    many_cases = "\n".join(f"الدعوى رقم {1000 + i} لسنة 2025" for i in range(500))
    flt_500 = PlaceholderFilter(detector, InMemoryPlaceholderStore())
    with redaction_scope("conversation", uuid.uuid4()):
        call_500 = flt_500.prepare([LLMMessage.user(many_cases)])
        assert "1000" not in call_500.messages[0].content
        assert "1499" not in call_500.messages[0].content
        t0 = time.perf_counter()
        call_500_turn2 = flt_500.prepare([LLMMessage.user(many_cases)])
        elapsed_prep = time.perf_counter() - t0
        assert "1000" not in call_500_turn2.messages[0].content
        assert "1499" not in call_500_turn2.messages[0].content
        assert elapsed_prep < 1.0, f"prepare(500 stored cases) took {elapsed_prep:.2f}s"
    # Leading-zero slash variant matches stored case on Turn 2.
    _t1_lz, t2_lz = _run_turns(["الدعوى رقم 3 لسنة 2025 عمال", "ملف رقم 2025/03"])
    assert "[رقم_قضية_1]" in t2_lz

    # #49: Single line break inside case number and IBAN; blank line does not bridge.
    assert [
        s.text
        for s in detector.detect("الدعوى رقم 2345 لسنة\n2025 عمال")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == ["2345 لسنة\n2025"]
    assert [
        s.text
        for s in detector.detect("حسابي EG38 0019 0005 0000\n0000 2631 8000 2")
        if s.entity_type is EntityType.IBAN
    ] == ["EG38 0019 0005 0000\n0000 2631 8000 2"]
    assert [
        s
        for s in detector.detect("الدعوى رقم 2345 لسنة\n\n2025 عمال")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == []
    assert [
        s
        for s in detector.detect("حسابي EG38 0019 0005 0000\n\n0000 2631 8000 2")
        if s.entity_type is EntityType.IBAN
    ] == []

    # #50: Markdown/table/dash punctuation and parens around case number.
    for md_txt in (
        "**رقم الدعوى:** 2345 لسنة 2025",
        "| رقم الدعوى | 2345 لسنة 2025 |",
        "رقم الدعوى - 2345 لسنة 2025",
        "الدعوى رقم (2345) لسنة 2025",
        "**رقم الدعوى:**\n2345 لسنة 2025",
    ):
        found = [
            s.text
            for s in detector.detect(md_txt)
            if s.entity_type is EntityType.CASE_NUMBER
        ]
        assert len(found) == 1 and "2345" in found[0] and "2025" in found[0], (
            md_txt,
            found,
        )
    (t1_paren,) = _run_turns(["الدعوى رقم (2345 لسنة 2025)"])
    assert t1_paren == "الدعوى رقم ([رقم_قضية_1])"

    # #51: Court/police-station phrase between number and "لسنة".
    for mid_txt in (
        "الجنحة رقم 2345 جنح الدقي لسنة 2025",
        "الدعوى رقم 2345 عمال لسنة 2025",
        "محضر رقم 567 إداري قسم المعادي لسنة 2025",
    ):
        found = [
            s.text
            for s in detector.detect(mid_txt)
            if s.entity_type is EntityType.CASE_NUMBER
        ]
        assert len(found) == 1, (mid_txt, found)
    t1_mid, t2_mid = _run_turns(
        ["الجنحة رقم 2345 جنح الدقي لسنة 2025", "بخصوص 2345 لسنة 2025"]
    )
    assert "[رقم_قضية_1]" in t1_mid and "[رقم_قضية_1]" in t2_mid

    # #52: Dot-separated IBAN on Turn 1 and Turn 2; trailing sentence dot kept.
    t1_dot, t2_dot = _run_turns(
        [
            "حسابي EG380019000500000000263180002.",
            "رقم الحساب EG38.0019.0005.0000.0000.2631.8000.2.",
        ]
    )
    assert t1_dot == "حسابي [آيبان_1]."
    assert t2_dot == "رقم الحساب [آيبان_1]."

    # #53: Letters touching either end of Egyptian IBAN still match.
    for touch_txt in (
        "IBANEG380019000500000000263180002",
        "EG380019000500000000263180002EGP",
    ):
        assert [
            s.text
            for s in detector.detect(touch_txt)
            if s.entity_type is EntityType.IBAN
        ] == ["EG380019000500000000263180002"], touch_txt
    _t1_t, t2_t = _run_turns(
        [
            "حسابي EG380019000500000000263180002",
            "IBANEG380019000500000000263180002EGP",
        ]
    )
    assert "[آيبان_1]" in t2_t

    # #54: Bank-grouped EG IBAN missing digit without cue; trailing amount kept.
    assert [
        s.text
        for s in detector.detect("حول على EG38 0019 0005 0000 0000 2631 8000")
        if s.entity_type is EntityType.IBAN
    ] == ["EG38 0019 0005 0000 0000 2631 8000"]
    (t1_amt,) = _run_turns(["حول على EG38 0019 0005 0000 0000 2631 8000 50 جنيه"])
    assert "50 جنيه" in t1_amt
    assert "EG38" not in t1_amt

    # #55: Diacritics and optional ال in placeholder labels (whole + streamed);
    # unbracketed prose "رقم القضية 1" / "الشخص 1" stays untouched.
    flt_55 = PlaceholderFilter(detector, InMemoryPlaceholderStore())
    with redaction_scope("conversation", uuid.uuid4()):
        call_55 = flt_55.prepare(
            [
                LLMMessage.user(
                    "الدعوى رقم 2345 لسنة 2025 عمال والعميل اسمه محمود سعيد وحسابي "
                    "EG380019000500000000263180002 ورقمي القومي 29901011234567"
                )
            ]
        )
        for ph_var in (
            "[رقم_قضيّة_1]",
            "[رقم_القضية_1]",
            "[الرقم_القومي_1]",
            "[الشخص_1]",
            "[الآيبان_1]",
        ):
            assert "[" not in call_55.restore(f"بيان: {ph_var}."), ph_var
            streamed = "".join(call_55.restore_stream(iter(f"بيان: {ph_var}.")))
            assert "[" not in streamed, (ph_var, streamed)
        unbracketed = flt_55.prepare([LLMMessage.user("راجع رقم القضية 1 مع الشخص 1")])
        assert "رقم القضية 1" in unbracketed.messages[0].content
        assert "الشخص 1" in unbracketed.messages[0].content

    # #56: Wired English case cues (avoiding bare date-like "in case 05/2025").
    assert [
        s.text
        for s in detector.detect("Case No. 1234/2025 was filed")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == ["1234/2025"]
    assert [
        s.text
        for s in detector.detect("My case number is 2345 لسنة 2025")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == ["2345 لسنة 2025"]
    for en_clean in ("Law 14/2025 applies", "in case 05/2025 is filed"):
        assert [
            s
            for s in detector.detect(en_clean)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == [], en_clean

    # Post-gate security + preflight regression tests (PR #598 Round 5):
    # 1) No quadratic ReDoS in _STORED_CASE_SCAN_RE / _redact().
    flt_redos = PlaceholderFilter(detector, InMemoryPlaceholderStore())
    with redaction_scope("conversation", uuid.uuid4()):
        flt_redos.prepare([LLMMessage.user("الدعوى رقم 1234 لسنة 2025")])
        for hostile in (
            "1 و " * 2000 + "x",
            "(1) و " * 1000 + "x",
            "1/2 و " * 1000 + "x",
            "الدعوى رقم " + " و ".join(str(1000 + i) for i in range(2000)),
        ):
            t0 = time.perf_counter()
            flt_redos.prepare([LLMMessage.user(hostile)])
            elapsed = time.perf_counter() - t0
            assert elapsed < 0.25, (
                f"ReDoS regression: {len(hostile)} chars in {elapsed:.3f}s"
            )

    # 2) Turn-2 RTL & leading-zero symmetry (10..99, 003, 12/34/2025, 2025/(1234)).
    for t1_v, t2_v, leaked in (
        ("الدعوى رقم 42 لسنة 2025 عمال", "ملف رقم 2025/42", "2025/42"),
        ("الدعوى رقم 42 لسنة 2025 عمال", "ملف رقم 2025-42", "2025-42"),
        ("الدعوى رقم 42 لسنة 2025 عمال", "ملف رقم 2025\\42", "2025\\42"),
        ("الدعوى رقم 42 لسنة 2025 عمال", "ملف رقم 2025\u201342", "2025\u201342"),
        ("الدعوى رقم 12 لسنة 2025 عمال", "ملف رقم 2025/12", "2025/12"),
        ("الدعوى رقم 12 لسنة 2025 عمال", "ملف رقم 2025\\12", "2025\\12"),
        ("الدعوى رقم 03 لسنة 2025 عمال", "ملف رقم 3 لسنة 2025", "3 لسنة 2025"),
        ("الدعوى رقم 03 لسنة 2025 عمال", "ملف رقم 2025/003", "2025/003"),
        ("الدعوى رقم 12/34 لسنة 2025 عمال", "ملف رقم 12/34/2025", "12/34/2025"),
        ("الدعوى رقم 1234 لسنة 2025 عمال", "ملف رقم 2025/(1234)", "1234"),
    ):
        _t1, t2 = _run_turns([t1_v, t2_v])
        assert leaked not in t2, (t1_v, t2_v, t2)
    t1_reuse, t2_reuse = _run_turns(["الدعوى رقم 12 لسنة 2025 عمال", "ملف رقم 2025/12"])
    assert "[رقم_قضية_1]" in t1_reuse and t2_reuse == "ملف رقم [رقم_قضية_1]"

    # 3) Turn-2 non-tail coordinated members (100 in 100 و 200 لسنة 2024, slash lists).
    for t1_c, t2_c, leaked_tok in (
        ("الدعوى رقم 100 لسنة 2024 عمال", "القضية رقم 100 و 200 لسنة 2024", "100"),
        (
            "الدعوى رقم 100 لسنة 2024 عمال",
            "القضية رقم 100 و 200 و 300 لسنة 2024",
            "100",
        ),
        ("الدعوى رقم 100 لسنة 2024 عمال", "بخصوص 100/2024 و 200/2024", "100/2024"),
        ("الدعوى رقم 100 لسنة 2024 عمال", "ملف رقم 100/2024 و 999/2024", "100/2024"),
        ("الدعوى رقم 100 و 200 لسنة 2024", "بخصوص 100، 200 لسنة 2024", "100"),
    ):
        _t1, t2 = _run_turns([t1_c, t2_c])
        assert leaked_tok not in t2, (t1_c, t2_c, t2)

    # 4) Turn-2 law-spoofing negative tests (Arabic comma + English bare words).
    for spoof, tok in (
        ("See my law 1234/2025", "1234/2025"),
        ("court rejected lawsuit law 1234/2025", "1234/2025"),
        ("under the act 1234/2025", "1234/2025"),
        ("per regulations 1234/2025", "1234/2025"),
        ("قانون العمل، راجع رقم 1234 لسنة 2025", "1234 لسنة 2025"),
        ("قانون 15 لسنة 2020، رقم 1234 لسنة 2025", "1234 لسنة 2025"),
        ("قضيتي عن قانون العمل، وبرقم 1234 لسنة 2025", "1234 لسنة 2025"),
        ("قانون العمل, 1234/2025", "1234/2025"),
    ):
        _t1, t2 = _run_turns(["الدعوى رقم 1234 لسنة 2025 عمال", spoof])
        assert tok not in t2, (spoof, t2)
    _t1_keep, t2_keep = _run_turns(
        ["الدعوى رقم 14 لسنة 2025 عمال", "قانون العمل، رقم 14 لسنة 2025"]
    )
    assert t2_keep == "قانون العمل، رقم 14 لسنة 2025"

    # 5) Turn-2 format variants: \\r\\n, \\t, mid-court newline/ال/marks.
    for fmt_t2 in (
        "ملف رقم 1234\\r\\nلسنة\\r\\n2025",
        "ملف رقم 1234\\tلسنة\\t2025",
        "ملف رقم 1234\nعمال لسنة 2025",
        "ملف رقم 1234 العمالية لسنة 2025",
        "ملف رقم 1234 جُنَح لسنة 2025",
    ):
        _t1, t2 = _run_turns(["الدعوى رقم 1234 لسنة 2025 عمال", fmt_t2])
        assert "[رقم_قضية_1]" in t2, (fmt_t2, t2)

    # 6) #55 streaming parity for [رقم_الهاتف_1], [رقم_هاتف_1], bidi around "_".
    flt_ph = PlaceholderFilter(detector, InMemoryPlaceholderStore())
    with redaction_scope("conversation", uuid.uuid4()):
        call_ph = flt_ph.prepare(
            [
                LLMMessage.user(
                    "الدعوى رقم 2345 لسنة 2025 عمال ورقمي 01012345678 "
                    "وحسابي EG380019000500000000263180002"
                )
            ]
        )
        for ph_alias in (
            "[رقم_الهاتف_1]",
            "[رقم_هاتف_1]",
            "[الرقم_الهاتف_1]",
            "[رقم_الآيبان_1]",
            "[رقم\u200f_\u200fقضية_1]",
        ):
            whole = call_ph.restore(f"بيان: {ph_alias}.")
            streamed = "".join(call_ph.restore_stream(iter(f"بيان: {ph_alias}.")))
            assert whole == streamed and "[" not in whole and "]" not in whole, (
                ph_alias,
                whole,
                streamed,
            )

    # 7) #47 full court suffixes in _LIST_JOIN_RE.
    for join_txt in (
        "الدعوى رقم 2345 لسنة 2025 جنايات و 2346 لسنة 2025",
        "الدعوى رقم 2345 لسنة 2025 عمالي و 2346 لسنة 2025",
    ):
        j_hits = [
            s.text
            for s in detector.detect(join_txt)
            if s.entity_type is EntityType.CASE_NUMBER
        ]
        assert len(j_hits) == 2, (join_txt, j_hits)

    # 8) #51 digits in court names & coordinated mid-court lists.
    assert [
        s.text
        for s in detector.detect("الجنحة رقم 2345 جنح 6 أكتوبر لسنة 2025")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == ["2345 جنح 6 أكتوبر لسنة 2025"]
    (t1_mc,) = _run_turns(["القضية رقم 2345 جنح الدقي و 2346 جنح الدقي لسنة 2025"])
    assert "2345" not in t1_mc and "2346" not in t1_mc

    # 9) #54 IBAN currency trim variants.
    for amt_txt, keep in (
        ("حول على EG38 0019 0005 0000 0000 2631 8000 50 جنيها", "50 جنيها"),
        ("حول على EG38 0019 0005 0000 0000 2631 8000 50 LE", "50 LE"),
        ("حول على EG38 0019 0005 0000 0000 2631 8000 5 جنيه", "5 جنيه"),
        ("حول على EG38 0019 0005 0000 0000 2631 800 50 جنيه", "50 جنيه"),
        ("حول على EG38 0019 0005 0000 0000 2631 8000 50\nجنيه", "50\nجنيه"),
        ("حول على EG38 0019 0005 0000 0000 2631 8000 50USD", "50USD"),
    ):
        (out_amt,) = _run_turns([amt_txt])
        assert keep in out_amt and "EG38" not in out_amt, (amt_txt, out_amt)

    # 10) #57 word boundaries (no FN on وائل/فادي/أنور/وزارة) + proclitics (no FP).
    for ok_57 in (
        "رفعت دعوى ضد وائل 4521 لسنة 2025",
        "رفعت دعوى ضد وليد 4521 لسنة 2025",
        "رفعت دعوى ضد فادي 4521 لسنة 2025",
        "رفعت دعوى ضد أنور 4521 لسنة 2025",
        "رفعت دعوى ضد فندق النيل 4521 لسنة 2025",
        "رفعت دعوى ضد وزارة العمل 4521 لسنة 2025",
    ):
        assert [
            s.text
            for s in detector.detect(ok_57)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == ["4521 لسنة 2025"], ok_57
    for fp_57 in (
        "رفعت دعوى بناء على المادة 69 14 لسنة 2025",
        "في القضية دي المادة 69 من 14 لسنة 2025",
        "الدعوى دي تطبيق المادة 10 من 14 لسنة 2025",
        "القضية دي حسب البند 5 من 14 لسنة 2025",
        "في الدعوى دي بدل السكن 3000 لسنة 2024",
    ):
        assert [
            s for s in detector.detect(fp_57) if s.entity_type is EntityType.CASE_NUMBER
        ] == [], fp_57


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


def test_pr598_round3_all_14_nrshousha_threads() -> None:
    """PR #598 Round 3 (2026-12-28): Threads #18-#31 regression matrix."""
    detector = RuleBasedDetector()

    def _new_filter():
        return (
            build_default_outbound_filter(store=InMemoryPlaceholderStore()),
            uuid.uuid4(),
        )

    # #18: unrecognized address tails are redacted & restored in Turn 1 via
    # ephemeral placeholders without persisting to Turn 2.
    for t1_text, tail, t2_text in (
        (
            "شارع النصر 01012345678 كفر طهرمس",
            "كفر طهرمس",
            "كفر طهرمس",
        ),
        (
            "شارع النصر ت 01012345678 بولاق الدكرور",
            "بولاق الدكرور",
            "بولاق الدكرور",
        ),
        (
            "شارع النصر 01012345678 12",
            "12",
            "المادة 12 من قانون العمل",
        ),
        (
            "شارع التحرير الدعوى 2345 لسنة 2025 عمال",
            "عمال",
            "قانون عمال مصر",
        ),
    ):
        flt, sid = _new_filter()
        with redaction_scope("conversation", sid):
            call1 = flt.prepare([LLMMessage.user(t1_text)])
            assert tail not in call1.messages[0].content, (t1_text, call1.messages[0])
            assert call1.restore(call1.messages[0].content) == t1_text
            call2 = flt.prepare([LLMMessage.user(t2_text)])
            assert call2.messages[0].content == t2_text

    # #19: short digit-bearing street bodies without overlaps are redacted.
    for street in ("ساكن في شارع 26 ", "ساكن في شارع 26 \nالدقي"):
        addrs = [
            s.text
            for s in detector.detect(street)
            if s.entity_type is EntityType.ADDRESS
        ]
        assert any("شارع 26" in a for a in addrs), (street, addrs)

    # #20: <num>/<yr> and <num> لسنة <yr> share one placeholder across turns,
    # while per-match is_slash keeps "15/3/2025" intact after "3 لسنة 2025".
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        c1 = flt.prepare([LLMMessage.user("القضية رقم 2345/2025")])
        c2 = flt.prepare([LLMMessage.user("2345 لسنة 2025")])
        assert "2345" not in c1.messages[0].content
        assert "2345" not in c2.messages[0].content
        assert "[رقم_قضية_1]" in c1.messages[0].content
        assert "[رقم_قضية_1]" in c2.messages[0].content

    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        c1 = flt.prepare([LLMMessage.user("القضية رقم 88/2025")])
        c2 = flt.prepare([LLMMessage.user("القضية رقم 88 لسنة 2025")])
        assert "[رقم_قضية_1]" in c1.messages[0].content
        assert "[رقم_قضية_1]" in c2.messages[0].content

    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        c1 = flt.prepare([LLMMessage.user("القضية رقم 3 لسنة 2025")])
        assert "[رقم_قضية_1]" in c1.messages[0].content
        c2 = flt.prepare([LLMMessage.user("فصلوني يوم 15/3/2025")])
        assert "15/3/2025" in c2.messages[0].content

    # #21 & #24: plural case nouns & شكوى override earlier قرار/law words.
    for txt, expected in (
        ("صدر قرار فصل وعندي محاضر رقم 45 لسنة 2025", "45 لسنة 2025"),
        ("شكوى رقم 55 لسنة 2025", "55 لسنة 2025"),
        ("شكواي رقم 55 لسنة 2025", "55 لسنة 2025"),
        ("شكاوي رقم 55 لسنة 2025", "55 لسنة 2025"),
        ("2345/2025 عمال كلي", "2345/2025"),  # #22
        ("رقم الدعوى\n2345 لسنة 2025", "2345 لسنة 2025"),  # #23
        ("رقم الدعوى\n2345/2025", "2345/2025"),  # #23
    ):
        found = [
            s.text
            for s in detector.detect(txt)
            if s.entity_type is EntityType.CASE_NUMBER
        ]
        assert expected in found, (txt, found)

    # #25: salaries with لسنة, non-consecutive year ranges, and ratios stay clear.
    for safe in (
        "رفعت قضية لأن مرتبي 5000 لسنة 2024",
        "في القضية اشتغلت من 2020/2024",
        "رفعت قضية وعايز 3/4 المبلغ و 100/50",
    ):
        assert [
            s.text
            for s in detector.detect(safe)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == [], safe

    # #26: LRM (U+200E) must be stripped properly in all date/slash guards.
    assert [
        s.text
        for s in detector.detect("رفعت القضية في 10\u200e/2025")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == []
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("القضية رقم 3/2025")])
        c_lrm = flt.prepare([LLMMessage.user("فصلوني يوم 15\u200e/\u200e3\u200e/2025")])
        assert "15\u200e/\u200e3\u200e/2025" in c_lrm.messages[0].content

    # #27: statutory adjective decrees (القرار الوزاري / الجمهوري) stay intact.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("القضية رقم 14 لسنة 2025")])
        for decree in (
            "القرار الوزاري رقم 14 لسنة 2025",
            "القرار الجمهوري رقم 14 لسنة 2025",
        ):
            out = flt.prepare([LLMMessage.user(decree)]).messages[0].content
            assert out == decree, (decree, out)

    # #28: unbroken mistyped EG IBAN must not swallow trailing amount "50".
    iban_txt = "حسابي EG38001900050000000026318000 50 جنيه"
    ibans = [
        s.text for s in detector.detect(iban_txt) if s.entity_type is EntityType.IBAN
    ]
    assert ibans == ["EG38001900050000000026318000"], ibans

    # #29: coordinated case-number list spacing shares one placeholder.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        c1 = flt.prepare([LLMMessage.user("القضيتين رقمي 100 و 200 لسنة 2024")])
        c2 = flt.prepare([LLMMessage.user("القضيتين رقمي 100 و200 لسنة 2024")])
        assert "[رقم_قضية_1]" in c1.messages[0].content
        assert "[رقم_قضية_1]" in c2.messages[0].content

    # #31: name boundary stops before definite/possessive case & account words.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        c1 = flt.prepare([LLMMessage.user("الموكل محمد علي القضية رقم 5 لسنة 2025")])
        assert "[شخص_1] القضية" in c1.messages[0].content
        c2 = flt.prepare([LLMMessage.user("محمد علي عايز يعرف حقوقه")])
        assert c2.messages[0].content.startswith("[شخص_1]")
    for txt, expected_name in (
        ("الموكل محمد علي البلاغ رقم 5 لسنة 2025", "محمد علي"),
        ("الموكل محمد علي قضيته رقم 5 لسنة 2025", "محمد علي"),
        ("الموكل محمد علي حسابه EG38001900050000000026318000", "محمد علي"),
        ("الموكل محمد علي إيميله test@example.com", "محمد علي"),
    ):
        found_p = [
            s.text for s in detector.detect(txt) if s.entity_type is EntityType.PERSON
        ]
        assert found_p == [expected_name], (txt, found_p)

    # Post-gate regression tests (Round 3 reviewer + security audit):
    # 1. Ephemeral/stored placeholder collision (single & multi-message) +
    #    same-call multi-word repeat redaction without Turn-2 persistence.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        msg = (
            "شارع النصر 01012345678 كفر طهرمس، "
            "وسأسافر إلى كفر طهرمس غداً. شارع التحرير 15"
        )
        call = flt.prepare([LLMMessage.user(msg)])
        out = call.messages[0].content
        assert "كفر طهرمس" not in out
        assert "شارع التحرير 15" not in out
        assert call.restore(out) == msg
        assert "".join(call.restore_stream([out[:10], out[10:]])) == msg
        t2 = flt.prepare([LLMMessage.user("كفر طهرمس و شارع التحرير 15")])
        assert "كفر طهرمس" in t2.messages[0].content
        assert "شارع التحرير 15" not in t2.messages[0].content

    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        c_multi = flt.prepare(
            [
                LLMMessage.user("شارع النصر 01012345678 كفر طهرمس"),
                LLMMessage.user("شارع الهرم"),
            ]
        )
        assert c_multi.restore(c_multi.messages[0].content) == (
            "شارع النصر 01012345678 كفر طهرمس"
        )
        assert c_multi.restore(c_multi.messages[1].content) == "شارع الهرم"

    # 2. Short streets without trailing space & no 2-letter non-digit FPs.
    for s_txt in (
        "ساكن في شارع 26",
        "ساكن في شارع 26\nالدقي",
        "ساكن في شارع 26، الدقي",
        "ساكن في شارع 26.",
        "ساكن في شارع 5 ",
    ):
        assert any(
            s.entity_type is EntityType.ADDRESS for s in detector.detect(s_txt)
        ), s_txt
    for non_addr in ("عمارة ما ", "ساكن في شارع ال "):
        assert not any(
            s.entity_type is EntityType.ADDRESS for s in detector.detect(non_addr)
        ), non_addr

    # 3. 1999/25 must not flip or collide with 25 لسنة 1999; RTL Turn-2 matching.
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("القضية رقم 1999/25")])
        assert (
            "1999/25"
            not in flt.prepare([LLMMessage.user("بخصوص 1999/25")]).messages[0].content
        )
        diff = (
            flt.prepare([LLMMessage.user("القضية رقم 25 لسنة 1999")])
            .messages[0]
            .content
        )
        assert "[رقم_قضية_2]" in diff

    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("القضية رقم 5/2025")])
        c_rtl = flt.prepare([LLMMessage.user("القضية رقم 2025/5")])
        assert "[رقم_قضية_1]" in c_rtl.messages[0].content
        assert (
            "2025/5"
            not in flt.prepare([LLMMessage.user("القضية 2025/5")]).messages[0].content
        )
        assert (
            flt.prepare([LLMMessage.user("بخصوص 2025/5")]).messages[0].content
            == "بخصوص 2025/5"
        )

    for init_rtl, t2_rtl in (
        ("القضية رقم 2025/88", "ملف 2025/88"),
        ("القضية رقم 2025/2345", "ملف 2025/2345"),
    ):
        flt, sid = _new_filter()
        with redaction_scope("conversation", sid):
            flt.prepare([LLMMessage.user(init_rtl)])
            assert (
                t2_rtl.split()[1]
                not in flt.prepare([LLMMessage.user(t2_rtl)]).messages[0].content
            )

    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("القضية رقم 100/25")])
        assert (
            flt.prepare([LLMMessage.user("وصلني 1/100/25")]).messages[0].content
            == "وصلني 1/100/25"
        )

    # 4. CRLF / LRM / ZWSP headings & cue tails + ZWSP inside لسنة.
    for case_bidi, expected in (
        ("رقم الدعوى\r\n2345 لسنة 2025", "2345 لسنة 2025"),
        ("رقم الدعوى\r\n2345/2025", "2345/2025"),
        ("رقم الدعوى\u200e\n2345 لسنة 2025", "2345 لسنة 2025"),
        ("رقم الدعوى\u200e 2345 لسنة 2025", "2345 لسنة 2025"),
        ("رقم الدعوى\u200b 2345 لسنة 2025", "2345 لسنة 2025"),
        ("الدعوى\u200e 2345/2025", "2345/2025"),
    ):
        assert expected in [
            s.text
            for s in detector.detect(case_bidi)
            if s.entity_type is EntityType.CASE_NUMBER
        ], case_bidi
    assert [
        s.text
        for s in detector.detect("بتاريخ\u200e 3/2025")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == []
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare([LLMMessage.user("الدعوى رقم 2345 لسنة 2025")])
        assert (
            "[رقم_قضية_1]"
            in flt.prepare([LLMMessage.user("في الدعوى 2345 ل\u200bسنة 2025")])
            .messages[0]
            .content
        )

    # 5. Topic-qualified real case numbers stay redacted (no regression vs main).
    for topic_case, expected in (
        ("دعوى عمال 2345 لسنة 2025", "2345 لسنة 2025"),
        ("دعوى نفقة 2345 لسنة 2025", "2345 لسنة 2025"),
        ("قضية عمال 2345/2025", "2345/2025"),
        ("جنحة تبديد 2345 لسنة 2025", "2345 لسنة 2025"),
        ("محضر شرطة 2345 لسنة 2025", "2345 لسنة 2025"),
        ("استئناف مدني 2345 لسنة 2025", "2345 لسنة 2025"),
        ("شكوى عمالية 2345 لسنة 2025", "2345 لسنة 2025"),
    ):
        assert expected in [
            s.text
            for s in detector.detect(topic_case)
            if s.entity_type is EntityType.CASE_NUMBER
        ], topic_case

    # 6. Statute titles stay intact in Turn 1 AND Turn 2.
    statute_titles = (
        "قانون الجنايات والجنح رقم 5 لسنة 2020",
        "قانون الجنح والجنايات رقم 5 لسنة 2020",
        "قانون تنظيم الشكاوى والتظلمات رقم 10 لسنة 2020",
        "قانون الدعاوى والتظلمات رقم 10 لسنة 2020",
        "قانون تنظيم الشكاوى رقم 10 لسنة 2020",
        "قرار جمهوري بشأن الشكاوى رقم 10 لسنة 2020",
        "قانون حالات وإجراءات الطعن والتظلم رقم 57 لسنة 1959",
    )
    flt, sid = _new_filter()
    with redaction_scope("conversation", sid):
        flt.prepare(
            [
                LLMMessage.user(
                    "القضية رقم 5 لسنة 2020 والقضية رقم 10 لسنة 2020 "
                    "والقضية رقم 57 لسنة 1959"
                )
            ]
        )
        for st in statute_titles:
            assert [
                s.text
                for s in detector.detect(st)
                if s.entity_type is EntityType.CASE_NUMBER
            ] == [], st
            assert flt.prepare([LLMMessage.user(st)]).messages[0].content == st, st

    # 7. Mistyped EG IBAN with separator after EG or ZWSP inside tail.
    for txt_i, exp_i in (
        (
            "حسابي EG 38001900050000000026318000 50 جنيه",
            "EG 38001900050000000026318000",
        ),
        (
            "حسابي EG-38001900050000000026318000 50 جنيه",
            "EG-38001900050000000026318000",
        ),
        (
            "حسابي EG\u200e38001900050000000026318000 50 جنيه",
            "EG\u200e38001900050000000026318000",
        ),
        (
            "حسابي EG38001900050000000026318000\u200b12",
            "EG38001900050000000026318000\u200b12",
        ),
    ):
        assert [
            s.text for s in detector.detect(txt_i) if s.entity_type is EntityType.IBAN
        ] == [exp_i], txt_i

    # 8. Long (>40-char) preceding citation in a list still propagates cue.
    long_list = "القضية رقم 1234567/1234567 لسنة 2025 القضائية، رقم 2345/2025"
    found_ll = [
        s.text
        for s in detector.detect(long_list)
        if s.entity_type is EntityType.CASE_NUMBER
    ]
    assert "2345/2025" in found_ll and "1234567/1234567 لسنة 2025" in found_ll, found_ll
    long_jud = "القضية رقم 1234567/1234567 لسنة 89 القضائية، رقم 2345/2025"
    found_lj = [
        s.text
        for s in detector.detect(long_jud)
        if s.entity_type is EntityType.CASE_NUMBER
    ]
    assert "2345/2025" in found_lj and "1234567/1234567 لسنة 89 القضائية" in found_lj, (
        found_lj
    )


def test_scrum_529_pr_598_round6_regressions() -> None:
    """PR #598 Round-6: Noura #58–#66 verbatim + ReDoS linearity."""
    from services.llm.redaction import (
        InMemoryPlaceholderStore,
        PlaceholderFilter,
        redaction_scope,
    )
    from services.llm.redaction.filter import _defuse

    detector = RuleBasedDetector()

    # #58: Cubic ReDoS in _defuse / _PLACEHOLDER must run strictly O(N).
    t0 = time.perf_counter()
    evil_1 = "رقم" + "\u200e" * 1000 + "قومي" + "ـ" * 1000 + "x"
    _defuse(evil_1)
    t1 = (time.perf_counter() - t0) * 1000
    t0 = time.perf_counter()
    evil_2 = "رقم" + "\u200e" * 2000 + "قومي" + "ـ" * 2000 + "x"
    _defuse(evil_2)
    t2 = (time.perf_counter() - t0) * 1000
    assert t2 < 50, t2
    assert t2 / max(t1, 1.0) < 3.5, (t1, t2)

    # #59: Different courts with same number+year must NOT collide.
    store_59 = InMemoryPlaceholderStore()
    flt_59 = PlaceholderFilter(detector, store_59)
    with redaction_scope("conversation", uuid.uuid4()):
        c59 = flt_59.prepare(
            [
                LLMMessage.user(
                    "الدعوى رقم 100 جنح الدقي لسنة 2024 "
                    "والدعوى رقم 100 عمال الجيزة لسنة 2024"
                )
            ]
        )
        out_59 = c59.messages[0].content
        assert "[رقم_قضية_1]" in out_59 and "[رقم_قضية_2]" in out_59, out_59
        restored_59 = c59.restore(out_59)
        assert "100 جنح الدقي لسنة 2024" in restored_59
        assert "100 عمال الجيزة لسنة 2024" in restored_59
        # Ambiguous bare Turn-2 restores verbatim without inventing a court.
        c59_bare = flt_59.prepare([LLMMessage.user("القضية 100 لسنة 2024")])
        assert "[رقم_قضية_" in c59_bare.messages[0].content
        assert c59_bare.restore(c59_bare.messages[0].content) == "القضية 100 لسنة 2024"

    # #60: Mid-court gap must not swallow prefixed laws or facts/dismissal.
    t60_a = "الدعوى رقم 100 عمال وفقا للقانون رقم 14 لسنة 2025"
    flt_60 = PlaceholderFilter(detector, InMemoryPlaceholderStore())
    with redaction_scope("conversation", uuid.uuid4()):
        out_60a = flt_60.prepare([LLMMessage.user(t60_a)]).messages[0].content
        assert "وفقا للقانون رقم 14 لسنة 2025" in out_60a, out_60a
    t60_b = "الدعوى رقم 100 محكمة الجيزة واتفصلت من شغلي سنة 2024"
    with redaction_scope("conversation", uuid.uuid4()):
        out_60b = flt_60.prepare([LLMMessage.user(t60_b)]).messages[0].content
        assert "واتفصلت من شغلي سنة 2024" in out_60b, out_60b

    # #61, #62, #63, #66: After storing القضية رقم 14 لسنة 2025 / 2010 لسنة 2025.
    flt_61 = PlaceholderFilter(detector, InMemoryPlaceholderStore())
    with redaction_scope("conversation", uuid.uuid4()):
        flt_61.prepare([LLMMessage.user("القضية رقم 14 لسنة 2025")])
        for kept_law in (
            "القانونين رقمي 12 لسنة 2003 و14 لسنة 2025",
            "قانون العمل\n\nرقم 14 لسنة 2025",
            '"law_number": "14/2025"',
            "قرار رقم 14 لسنة 2025 بشأن الاجازات",
            "الفاتورة 14/2025",
            "السنة المالية 14/2025",
        ):
            assert (
                flt_61.prepare([LLMMessage.user(kept_law)]).messages[0].content
                == kept_law
            ), kept_law
        for redacted_case in (
            "قرار النيابة رقم 14 لسنة 2025",
            "قرار الطعن رقم 14 لسنة 2025",
            "قرار الفصل رقم 14 لسنة 2025",
            "14/2025 وصلت لفين",
        ):
            out_rc = (
                flt_61.prepare([LLMMessage.user(redacted_case)]).messages[0].content
            )
            assert "[رقم_قضية_1]" in out_rc, (redacted_case, out_rc)

    # #63: Year-like case number 2010/2025 matches stored 2010 لسنة 2025.
    flt_63 = PlaceholderFilter(detector, InMemoryPlaceholderStore())
    with redaction_scope("conversation", uuid.uuid4()):
        flt_63.prepare([LLMMessage.user("القضية رقم 2010 لسنة 2025")])
        out_63a = (
            flt_63.prepare([LLMMessage.user("القضية 2010/2025 وصلت لايه")])
            .messages[0]
            .content
        )
        out_63b = (
            flt_63.prepare([LLMMessage.user("القضية رقم 2010/2025")])
            .messages[0]
            .content
        )
        assert "[رقم_قضية_1]" in out_63a and "[رقم_قضية_2]" not in out_63b, (
            out_63a,
            out_63b,
        )
    assert [
        s.text
        for s in detector.detect("2010/2025")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == []

    # #64: Shared-year coordinated cases with per-case court words.
    flt_64 = PlaceholderFilter(detector, InMemoryPlaceholderStore())
    with redaction_scope("conversation", uuid.uuid4()):
        flt_64.prepare([LLMMessage.user("القضايا رقم 100 مدني و 200 عمال لسنة 2024")])
        c64_200 = flt_64.prepare([LLMMessage.user("200 لسنة 2024 وصلت لفين")])
        assert "[رقم_قضية_" in c64_200.messages[0].content
        assert "200 عمال لسنة 2024" in c64_200.restore(c64_200.messages[0].content)
        c64_100 = flt_64.prepare([LLMMessage.user("100 لسنة 2024")])
        rest_100 = c64_100.restore(c64_100.messages[0].content)
        assert rest_100 == "100 مدني لسنة 2024", rest_100

    # #65: Non-Egyptian IBAN touching IBAN prefix or ISO currency code.
    for txt_i65, exp_i65 in (
        ("IBANSA0380000000608010167519", "SA0380000000608010167519"),
        ("ibanDE89370400440532013000", "DE89370400440532013000"),
        ("SA0380000000608010167519SAR", "SA0380000000608010167519"),
        ("IBANSA0380000000608010167519SAR", "SA0380000000608010167519"),
    ):
        assert [
            s.text for s in detector.detect(txt_i65) if s.entity_type is EntityType.IBAN
        ] == [exp_i65], txt_i65
    for bad_i65 in (
        "MYIBANSA0380000000608010167519",
        "IBANSA0080000000608010167519",
        "SA0080000000608010167519SAR",
    ):
        assert [
            s.text for s in detector.detect(bad_i65) if s.entity_type is EntityType.IBAN
        ] == [], bad_i65

    # Round-6 hardening regressions (#60, #61, #62, #66).
    for narr_60 in (
        "الدعوى رقم 100 مدني ومرتبي زاد سنة 2024",
        "الدعوى رقم 100 عمال طردوني سنة 2024",
        "الدعوى رقم 100 جنح الدقي وبعدين سافرت سنة 2024",
    ):
        assert [
            s.text
            for s in detector.detect(narr_60)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == [], narr_60
    assert [
        s.text
        for s in detector.detect("الجنحة رقم 2345 جنح 6 أكتوبر لسنة 2025")
        if s.entity_type is EntityType.CASE_NUMBER
    ] == ["2345 جنح 6 أكتوبر لسنة 2025"]
    with redaction_scope("conversation", uuid.uuid4()):
        flt_h6 = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt_h6.prepare([LLMMessage.user("القضية رقم 14 لسنة 2025")])
        for red_h6 in (
            "طبقا لقانون العمل ده موضوع تاني\n\nرقم 14 لسنة 2025",
            "قرار المحكمة رقم 14 لسنة 2025",
            "قرار القاضي رقم 14 لسنة 2025",
            "14/2025 وصلت لفين",
        ):
            out_h6 = flt_h6.prepare([LLMMessage.user(red_h6)]).messages[0].content
            assert "[رقم_قضية_1]" in out_h6, (red_h6, out_h6)
        assert (
            flt_h6.prepare([LLMMessage.user("عقد رقم 14/2025")]).messages[0].content
            == "عقد رقم 14/2025"
        )

    # Dual Goldfish Gate Round-6 regressions (#59-#66):
    # #60: Real Egyptian courts + diacritics/tatweel/invisibles + charges blocked.
    for real_court in (
        "الدعوى رقم 100 جنح اسكندرية لسنة 2024",
        "الدعوى رقم 100 جنح دقي لسنة 2024",
        "الدعوى رقم 100 جنح بني سويف لسنة 2024",
        "الدعوى رقم 100 جنح سيدي جابر لسنة 2024",
        "الدعوى رقم 100 جنح عين شمس لسنة 2024",
        "الدعوى رقم 100 جنح السيدة زينب لسنة 2024",
        "الدعوى رقم 100 جنح ال\u200bدقي لسنة 2024",
        "الدعوى رقم 100 جُنَحُ الدُّقِّي لسنة 2024",
        "الدعوى رقم 100 جـنـح 6 أكتوبـر لسنة 2025",
    ):
        assert [
            s
            for s in detector.detect(real_court)
            if s.entity_type is EntityType.CASE_NUMBER
        ], real_court
    for swallowed_charge in (
        "الدعوى رقم 100 عمال التمييز العنصري سنة 2024",
        "الدعوى رقم 100 جنح الاختلاس سنة 2024",
        "الدعوى رقم 100 عمال الصرف الصحي سنة 2024",
    ):
        assert [
            s
            for s in detector.detect(swallowed_charge)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == [], swallowed_charge

    # #61 + #62 + #66: Turn-2 obfuscation, judicial orders, JSON/comma/colon laws,
    # English "no." non-case cues, and court-suffix overrides.
    with redaction_scope("conversation", uuid.uuid4()):
        flt_gg = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt_gg.prepare([LLMMessage.user("القضية رقم 14 لسنة 2025")])
        for red_gg in (
            "قرار ال\u200bنيابة رقم 14 لسنة 2025",
            "قرار ال\u202eنيابة رقم 14 لسنة 2025",
            "قرار ال\ufeffنيابة رقم 14 لسنة 2025",
            "قرار هيئة التحقيق رقم 14 لسنة 2025",
            "قرار منع السفر رقم 14 لسنة 2025",
            "قرار القضاء رقم 14 لسنة 2025",
            "قرار نيابتي رقم 14 لسنة 2025",
            'قضيتي هو "law_number": "14/2025"',
            'القضية رقم "law_number": "14/2025"',
            "قانون العمل\n\nرقم 14 لسنة 2025 مرفوعة ضد الشركة",
            "بسبب قانون العمل\n\nرقم 14 لسنة 2025",
            "القانونين رقمي 12 لسنة 2003 و14 لسنة 2025 محكمة الجيزة",
            "القانونين رقمي 12 لسنة 2003 و 14 لسنة 2025 عن قضيتي",
            "عقد رقم 14/2025 محكمة الجيزة",
            "شيك رقم 14/2025 محكمة الجيزة",
        ):
            out_gg = flt_gg.prepare([LLMMessage.user(red_gg)]).messages[0].content
            assert "[رقم_قضية_1]" in out_gg, (red_gg, out_gg)
        for kept_gg in (
            '{"law_number": "14 لسنة 2025"}',
            "القانونين رقمي 12 لسنة 2003، 14 لسنة 2025",
            "القانونين 12 لسنة 2003، 14 لسنة 2025، و15 لسنة 2025",
            "قانون العمل:\n\nرقم 14 لسنة 2025",
            "contract no. 14/2025",
            "invoice no. 14/2025",
            "receipt no. 14/2025",
            "check no. 14/2025",
        ):
            out_k = flt_gg.prepare([LLMMessage.user(kept_gg)]).messages[0].content
            assert out_k == kept_gg, (kept_gg, out_k)

    # #63 reverse direction: slash stored first reuses [رقم_قضية_1].
    with redaction_scope("conversation", uuid.uuid4()):
        flt_63r = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt_63r.prepare([LLMMessage.user("القضية رقم 2010/2025")])
        assert (
            "[رقم_قضية_1]"
            in flt_63r.prepare([LLMMessage.user("القضية 2010 لسنة 2025")])
            .messages[0]
            .content
        )
        assert (
            "[رقم_قضية_1]"
            in flt_63r.prepare([LLMMessage.user("القضية 2025 لسنة 2010")])
            .messages[0]
            .content
        )

    # #64: Court names containing "و" (حلوان/أسيوط/أكتوبر) + comma+و lists.
    with redaction_scope("conversation", uuid.uuid4()):
        flt_64w = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt_64w.prepare(
            [LLMMessage.user("القضايا رقم 100 جنح حلوان و 200 عمال أسيوط لسنة 2024")]
        )
        r_200 = flt_64w.prepare([LLMMessage.user("200 عمال أسيوط لسنة 2024 وصلت لفين")])
        assert "[رقم_قضية_" in r_200.messages[0].content
        assert "200 عمال أسيوط لسنة 2024" in r_200.restore(r_200.messages[0].content)
        r_100 = flt_64w.prepare([LLMMessage.user("100 جنح حلوان لسنة 2024")])
        assert r_100.restore(r_100.messages[0].content) == "100 جنح حلوان لسنة 2024"
    with redaction_scope("conversation", uuid.uuid4()):
        flt_64c = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        c64c = flt_64c.prepare(
            [LLMMessage.user("القضايا رقم 100 مدني، 200 عمال، و300 تجاري لسنة 2024")]
        )
        assert "100" not in c64c.messages[0].content
        assert "200" not in c64c.messages[0].content
        assert "300" not in c64c.messages[0].content
        r_300 = flt_64c.prepare([LLMMessage.user("300 لسنة 2024")])
        assert r_300.restore(r_300.messages[0].content) == "300 تجاري لسنة 2024"

    # #65: Arbitrary mixed-case IBAN prefix + extended ISO-4217 currencies.
    for txt_mc, exp_mc in (
        ("iBANSA0380000000608010167519", "SA0380000000608010167519"),
        ("iBanDE89370400440532013000", "DE89370400440532013000"),
        ("SA0380000000608010167519IQD", "SA0380000000608010167519"),
        ("SA0380000000608010167519SDG", "SA0380000000608010167519"),
        ("SA0380000000608010167519SEK", "SA0380000000608010167519"),
    ):
        assert [
            s.text for s in detector.detect(txt_mc) if s.entity_type is EntityType.IBAN
        ] == [exp_mc], txt_mc

    # #59: Ambiguous slash preserves surface form; bare row doesn't swallow new court.
    with redaction_scope("conversation", uuid.uuid4()):
        flt_59s = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt_59s.prepare([LLMMessage.user("الدعوى رقم 100 جنح الدقي لسنة 2024")])
        flt_59s.prepare([LLMMessage.user("الدعوى رقم 100 عمال الجيزة لسنة 2024")])
        c_yr = flt_59s.prepare([LLMMessage.user("القضية 100 لسنة 2024")])
        c_sl = flt_59s.prepare([LLMMessage.user("100/2024 وصلت لفين")])
        assert c_yr.restore(c_yr.messages[0].content) == "القضية 100 لسنة 2024"
        assert c_sl.restore(c_sl.messages[0].content) == "100/2024 وصلت لفين"
    with redaction_scope("conversation", uuid.uuid4()):
        flt_59b = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt_59b.prepare([LLMMessage.user("الدعوى رقم 100 جنح الدقي لسنة 2024")])
        flt_59b.prepare([LLMMessage.user("الدعوى رقم 100 لسنة 2024")])
        c_new = flt_59b.prepare([LLMMessage.user("100 عمال الجيزة لسنة 2024")])
        assert "100 عمال الجيزة لسنة 2024" in c_new.restore(c_new.messages[0].content)

    # #58 Low: Unbracketed invisible/diacritic placeholder spoofs are defused.
    for spoof_ph in ("شخص\u200e_1", "شخصَ_1", "رقم\u200eقوميَ_1"):
        assert "شخص" not in _defuse(spoof_ph) or "_1" not in _defuse(spoof_ph), spoof_ph


def test_scrum_529_pr_598_round6_redos_and_gate_regressions() -> None:
    """PR #598 Round-6 Dual Goldfish Gate fixes: ReDoS linearity + #58-#66."""
    from services.llm.redaction import (
        InMemoryPlaceholderStore,
        PlaceholderFilter,
        redaction_scope,
    )
    from services.llm.redaction.detector_rules import (
        _CASE_NUMBER_YEAR_RE,
        _COORD_FIRST_NUM_RE,
    )
    from services.llm.redaction.filter import (
        _CASE_PREV_COORD_NUM_RE,
        _CASE_YEAR_TAIL_RE,
        _COORD_CASE_SPLIT_RE,
        _STORED_CASE_SCAN_RE,
        _canonical_case_keys,
        _defuse,
    )

    detector = RuleBasedDetector()

    # P0 ReDoS linearity across all 7 mid-court regexes + detect().
    regex_targets = [
        ("_STORED_CASE_SCAN_RE", _STORED_CASE_SCAN_RE.search),
        ("_CASE_NUMBER_YEAR_RE", _CASE_NUMBER_YEAR_RE.search),
        ("_COORD_CASE_SPLIT_RE", _COORD_CASE_SPLIT_RE.match),
        ("_CASE_YEAR_TAIL_RE", _CASE_YEAR_TAIL_RE.search),
        ("_CASE_PREV_COORD_NUM_RE", _CASE_PREV_COORD_NUM_RE.search),
        ("_COORD_FIRST_NUM_RE", _COORD_FIRST_NUM_RE.search),
        ("RuleBasedDetector.detect", detector.detect),
    ]
    for name, fn in regex_targets:
        for make_evil in (
            lambda n: "100 جنح" + "\u200b" * n + "الدقي" + "\u200b" * n + "X",
            lambda n: "100 جنح " + "\u200e" * n + "د" + "\u200e" * n + "x",
            lambda n: "100 جنح " + "د\u200e" * n + "قي " + " " * n + "لسنة 2024",
            lambda n: (
                "100 جنح " + "د" + "\u0640" * n + "ق" + "\u0640" * n + "ي لسنة 2024"
            ),
        ):
            t0 = time.perf_counter()
            fn(make_evil(100))
            t1 = (time.perf_counter() - t0) * 1000
            t0 = time.perf_counter()
            fn(make_evil(200))
            t2 = (time.perf_counter() - t0) * 1000
            assert t2 < 50, (name, t2)
            assert t2 / max(t1, 1.0) < 3.5, (name, t1, t2)

    # #58: Bidi overrides/isolates/word-joiner and tatweel separator in _defuse.
    for spoof_ph in (
        "شخص\u202e_1",
        "[شخص\u202e_1]",
        "شخص\u2060_1",
        "شخص\u2066_1",
        "شخص\u2069_1",
        "رقم\u202eقومي_1",
        "شخصـ1",
        "شخص\u200eـ1",
        "شخص\u200eـ\u200e1",
    ):
        assert _defuse(spoof_ph) != spoof_ph, spoof_ph

    # #60: Bidi courts, 4-token courts, and bare-سنة charges blocked.
    for court_txt in (
        "الدعوى رقم 100 جنح ال\u202eدقي لسنة 2024",
        "الدعوى رقم 100 جنح ال\u2060دقي لسنة 2024",
        "الدعوى رقم 100 جنح 6 اكت\u202eوبر لسنة 2025",
        "القضية رقم 100 جنح\u202e الدقي لسنة 2024",
        "الدعوى رقم 100 جنح قسم أول مدينة نصر لسنة 2024",
        "الدعوى رقم 100 جنح مستأنف قسم سيدي جابر لسنة 2024",
    ):
        assert [
            s
            for s in detector.detect(court_txt)
            if s.entity_type is EntityType.CASE_NUMBER
        ], court_txt
    for charge_txt in (
        "الدعوى رقم 100 جنح الرشوة سنة 2024",
        "الدعوى رقم 100 جنح الضرب سنة 2024",
        "الدعوى رقم 100 جنح التزوير سنة 2024",
        "الدعوى رقم 100 جنح القتل العمد سنة 2024",
        "الدعوى رقم 100 عمال التعسف الوظيفي سنة 2024",
        "الدعوى رقم 100 جنح خيانة الامانة سنة 2024",
        "الدعوى رقم 100 مدني التعويض سنة 2024",
        "الدعوى رقم 100 مدني ولكن المحامي اعتذر سنة 2024",
        "الدعوى رقم 100 عمال وكسبت الحكم سنة 2024",
        "الدعوى رقم 100 جنح وسرقوا عربيتي سنة 2024",
        "الدعوى رقم 100 عمال وعقدي اتفسخ سنة 2024",
    ):
        assert [
            s
            for s in detector.detect(charge_txt)
            if s.entity_type is EntityType.CASE_NUMBER
        ] == [], charge_txt

    # #61, #62, #66: Turn-2 judicial bodies, JSON/law/dash tails, non-case cues.
    with redaction_scope("conversation", uuid.uuid4()):
        flt = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt.prepare([LLMMessage.user("القضية رقم 14 لسنة 2025")])
        for must_redact in (
            '{"law_number": "14/2025", "case": true}',
            "القانونين 12 لسنة 2003، 14 لسنة 2025، عن قضيتي",
            "القانونين 12 لسنة 2003، 14 لسنة 2025، محكمة الجيزة",
            "القانونين 12 لسنة 2003، 14 لسنة 2025، جنح الدقي",
            "قانون العمل\n\nرقم 14 لسنة 2025 — مرفوعة ضد الشركة",
            "قانون العمل\n\nرقم 14 لسنة 2025، دي قضيتي",
            "قانون العمل\n\nرقم 14 لسنة 2025 بتاعتي",
            "قرار هيئة النيابة رقم 14 لسنة 2025",
            "قرار هيئة المحكمة رقم 14 لسنة 2025",
            "قرار جهة التحقيق رقم 14 لسنة 2025",
            "قرار الجهة القضائية رقم 14 لسنة 2025",
            "قرار مجلس القضاء الاعلى رقم 14 لسنة 2025",
            "قرار رئيس محكمة الجيزة رقم 14 لسنة 2025",
            "قرار رئيس النيابة رقم 14 لسنة 2025",
            "عقد رقم 14/2025 وصلت لفين",
            "عقد رقم 14/2025 في القضية",
            "عقد رقم 14/2025 عن قضيتي",
            "عقد رقم 14/2025 ضد الشركة",
        ):
            out = flt.prepare([LLMMessage.user(must_redact)]).messages[0].content
            assert "[رقم_قضية_1]" in out, (must_redact, out)
        for must_keep in (
            "قرار رقم 14 لسنة 2025 بشأن الاجازات",
            "قرار رئيس الجمهورية رقم 14 لسنة 2025",
            "contract number 14/2025",
            "invoice number 14/2025",
            "في قضيتي الفاتورة 14/2025",
        ):
            out_k = flt.prepare([LLMMessage.user(must_keep)]).messages[0].content
            assert out_k == must_keep, (must_keep, out_k)

    # #63: 1999/25 never collides with 25 لسنة 1999 in Pass 1 OR scanner;
    # bare 2010/2025 redacts after storing, while range cue keeps it intact.
    assert "25 لسنه 1999" not in _canonical_case_keys("1999/25")
    with redaction_scope("conversation", uuid.uuid4()):
        flt_1999 = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt_1999.prepare([LLMMessage.user("القضية رقم 25 لسنة 1999")])
        assert (
            flt_1999.prepare([LLMMessage.user("1999/25")]).messages[0].content
            == "1999/25"
        )
        assert (
            "[رقم_قضية_2]"
            in flt_1999.prepare([LLMMessage.user("القضية 1999/25")]).messages[0].content
        )
    with redaction_scope("conversation", uuid.uuid4()):
        flt_yr = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt_yr.prepare([LLMMessage.user("القضية رقم 2010/2025")])
        assert (
            "[رقم_قضية_1]"
            in flt_yr.prepare([LLMMessage.user("2010/2025")]).messages[0].content
        )
        assert (
            "[رقم_قضية_1]"
            in flt_yr.prepare([LLMMessage.user("2010/2025 وصلت لفين")])
            .messages[0]
            .content
        )
        assert (
            flt_yr.prepare([LLMMessage.user("خلال 2010/2025 زادت الأسعار")])
            .messages[0]
            .content
            == "خلال 2010/2025 زادت الأسعار"
        )
        for lead_2010 in ("شوف 2010/2025", "بخصوص 2010/2025"):
            assert (
                "[رقم_قضية_1]"
                in flt_yr.prepare([LLMMessage.user(lead_2010)]).messages[0].content
            ), lead_2010

    # #64 multi-item Turn-2 coordinated lists without leading cue.
    for t1_c, t2_c in (
        (
            "القضايا رقم 100 مدني، 200 عمال، و300 تجاري لسنة 2024",
            "100 مدني، 200 عمال، و300 تجاري لسنة 2024",
        ),
        (
            "القضايا رقم 100 مدني، 200 عمال، و300 تجاري لسنة 2024",
            "100 مدني و 200 عمال لسنة 2024",
        ),
        (
            "القضايا رقم 100 جنح حلوان و 200 عمال أسيوط لسنة 2024",
            "100 جنح حلوان و 200 عمال أسيوط لسنة 2024",
        ),
    ):
        with redaction_scope("conversation", uuid.uuid4()):
            flt_c = PlaceholderFilter(detector, InMemoryPlaceholderStore())
            flt_c.prepare([LLMMessage.user(t1_c)])
            out_c = flt_c.prepare([LLMMessage.user(t2_c)]).messages[0].content
            assert "100" not in out_c and "200" not in out_c, (t2_c, out_c)
            assert "مدني" not in out_c and "حلوان" not in out_c, (t2_c, out_c)

    # Bidi Turn-2 persistence (CASE_NUMBER + PERSON) + folded Finding #3 tails.
    with redaction_scope("conversation", uuid.uuid4()):
        flt_b = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt_b.prepare([LLMMessage.user("الدعوى رقم 100 جنح الدقي لسنة 2024")])
        assert (
            "[رقم_قضية_1]"
            in flt_b.prepare([LLMMessage.user("100 جنح ال\u202eدقي لسنة 2024")])
            .messages[0]
            .content
        )
        assert (
            "[رقم_قضية_1]"
            in flt_b.prepare(
                [LLMMessage.user("الدعوى رقم 100 جنح\u202e الدقي لسنة 2024")]
            )
            .messages[0]
            .content
        )
    with redaction_scope("conversation", uuid.uuid4()):
        flt_p = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt_p.prepare([LLMMessage.user("السيد أحمد حضر")])
        for bidi_name in ("أح\u202eمد", "أح\u2060مد", "أح\u2066مد"):
            assert (
                "[شخص_1]"
                in flt_p.prepare([LLMMessage.user(bidi_name)]).messages[0].content
            ), bidi_name
    with redaction_scope("conversation", uuid.uuid4()):
        flt_f3 = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt_f3.prepare([LLMMessage.user("القضية رقم 14 لسنة 2025")])
        for f3_txt in (
            "قرار رئيس الدائرة رقم 14 لسنة 2025",
            "قرار مجلس التأديب رقم 14 لسنة 2025",
            "قرار هيئة التحكيم رقم 14 لسنة 2025",
            '{"law_number": "14/2025", "case_id": "abc"}',
            '{"law_number": "14/2025", "my_case": true}',
            '{"law_number": "14/2025", "note": "my case"}',
            "قانون العمل\n\nرقم 14 لسنة 2025 بتاعة موكلي",
            "قانون العمل\n\nرقم 14 لسنة 2025 - دي بتاعتي",
            "قانون العمل\n\nرقم 14 لسنة 2025، عايز أستأنف",
            "طبقا لقانون العمل\n\nرقم 14 لسنة 2025",
            "حول قانون العمل\n\nرقم 14 لسنة 2025",
            "الفاتورة رقم 14/2025 بتاعة القضية",
            "contract no. 14/2025 in my case",
        ):
            out_f3 = flt_f3.prepare([LLMMessage.user(f3_txt)]).messages[0].content
            assert "[رقم_قضية_1]" in out_f3, (f3_txt, out_f3)

    # Final Bidi/WJ SSOT checks across PERSON space, PHONE digits, لسنة,
    # and stored 10/2025 followup tails.
    assert [
        s
        for s in detector.detect("الدعوى رقم 100 جنح الدقي لس\u202eنة 2024")
        if s.entity_type is EntityType.CASE_NUMBER
    ]
    assert [
        s
        for s in detector.detect("الدعوى رقم 100 ل\u2060سنة 2024")
        if s.entity_type is EntityType.CASE_NUMBER
    ]
    with redaction_scope("conversation", uuid.uuid4()):
        flt_sp = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt_sp.prepare([LLMMessage.user("السيد أحمد علي حضر")])
        for sp_n in (
            "أحمد\u202e علي",
            "أحمد \u202eعلي",
            "أحمد\u2060 علي",
            "أحمد\u2066 علي",
        ):
            assert (
                "[شخص_1]" in flt_sp.prepare([LLMMessage.user(sp_n)]).messages[0].content
            ), sp_n
    with redaction_scope("conversation", uuid.uuid4()):
        flt_ph = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt_ph.prepare([LLMMessage.user("رقمي 01012345678")])
        for ph_n in ("010\u202e12345678", "010\u206012345678", "010\u206612345678"):
            assert (
                "[هاتف_1]"
                in flt_ph.prepare([LLMMessage.user(ph_n)]).messages[0].content
            ), ph_n
    with redaction_scope("conversation", uuid.uuid4()):
        flt_10 = PlaceholderFilter(detector, InMemoryPlaceholderStore())
        flt_10.prepare([LLMMessage.user("القضية رقم 10 لسنة 2025")])
        for t10 in ("10/2025 وصلت لفين", "10/2025 بتاعة القضية"):
            assert (
                "[رقم_قضية_1]"
                in flt_10.prepare([LLMMessage.user(t10)]).messages[0].content
            ), t10
        assert (
            flt_10.prepare([LLMMessage.user("العقد بدأ 10/2025")]).messages[0].content
            == "العقد بدأ 10/2025"
        )


def test_pr598_round7_threads_67_to_78() -> None:
    """PR #598 Round 7 (#67-#78): exact Noura & Esraa examples + sibling variants."""
    detector = RuleBasedDetector()

    def _cases(text: str) -> list[str]:
        return [
            s.text
            for s in detector.detect(text)
            if s.entity_type is EntityType.CASE_NUMBER
        ]

    def _ibans(text: str) -> list[str]:
        return [
            s.text for s in detector.detect(text) if s.entity_type is EntityType.IBAN
        ]

    # #67: IndexError crash in _find_intl_ibans (Esraa + Noura blockers).
    assert _ibans("Article no 12 of the contract") == []
    assert _ibans("Law No. 14 of 2025 for the") == []
    assert _ibans("حسابي SA03800000006080101675191") == []

    # #68: Arabic comma between case word and number cue keeps context.
    for txt_68 in (
        "رفعت قضية، رقمها 1234 لسنة 2025",
        "الدعوى، رقم 1234 لسنة 2025",
        "محضر، برقم 55 لسنة 2024",
    ):
        assert _cases(txt_68), txt_68
    # Law word before Arabic comma still protects law citation.
    assert _cases("قانون العمل، رقم 14 لسنة 2025") == []

    # #69: Mixed-format coordinated lists redact both numbers.
    assert _cases("القضية رقم 100 لسنة 2024 و 200/2025") == [
        "100 لسنة 2024",
        "200/2025",
    ]
    assert _cases("القضية رقم 100 لسنة 2024 و 200-2025") == [
        "100 لسنة 2024",
        "200-2025",
    ]

    # #70: Standalone or cross-sentence case numbers without law cue.
    assert _cases("1234 لسنة 2025") == ["1234 لسنة 2025"]
    assert _cases("رقم 1234 لسنة 2025") == ["1234 لسنة 2025"]
    assert _cases("عندي قضية. رقمها 1234 لسنة 2025") == ["1234 لسنة 2025"]

    # #71: Bracketed year, /ق/, and English "of" under case cue.
    assert _cases("الدعوى رقم (1234) لسنة (2025)") == ["(1234) لسنة (2025)"]
    assert _cases("القضية رقم 1234/ق/2025") == ["1234/ق/2025"]
    assert _cases("case no. 1234 of 2025") == ["1234 of 2025"]

    # #72: Invisible bidi marks inside IBANs must still match.
    for mark in ("\u202a", "\u202e", "\u2060", "\u2066", "\u2069"):
        iban_bidi = f"EG38{mark}0019000500000000263180002"
        assert _ibans(iban_bidi) == [iban_bidi], repr(iban_bidi)

    # #73: Mistyped non-Egyptian IBAN with clause-level cue.
    assert _ibans("الآيبان بتاعي هو SA0380000000608010167510") == [
        "SA0380000000608010167510"
    ]

    # #74: Law titles containing case words stay unredacted.
    for law_74 in (
        "قانون رسوم الدعاوى رقم 5 لسنة 2010",
        "قانون إجراءات الدعوى رقم 5 لسنة 2010",
        "قانون الرسوم القضائية ورسوم التوثيق في القضايا رقم 90 لسنة 1944",
    ):
        assert _cases(law_74) == [], law_74

    # #75: English law citations must never match as Norwegian IBANs.
    assert _ibans("Article No. 49 of the Labour Law") == []
    assert _ibans("Law No. 14 of 1958 is the law") == []

    # #76: Turn-2 stored small case number with bare سنة/عام requires cue/court.
    with redaction_scope("conversation", uuid.uuid4()):
        flt_76 = build_default_outbound_filter(store=InMemoryPlaceholderStore())
        flt_76.prepare([LLMMessage.user("القضية رقم 10 لسنة 2024")])
        assert (
            flt_76.prepare([LLMMessage.user("اجازات 10 عام 2024")]).messages[0].content
            == "اجازات 10 عام 2024"
        )
    with redaction_scope("conversation", uuid.uuid4()):
        flt_76b = build_default_outbound_filter(store=InMemoryPlaceholderStore())
        flt_76b.prepare([LLMMessage.user("القضية رقم 7 لسنة 2025")])
        assert (
            flt_76b.prepare([LLMMessage.user("من 7 سنة 2025")]).messages[0].content
            == "من 7 سنة 2025"
        )

    # #77: Bracketed user text [رقم القضية 1234] must not lose 1234 via _defuse,
    # and _defuse/_drain symmetry guarantees it is never a restore echo oracle.
    with redaction_scope("conversation", uuid.uuid4()):
        flt_77 = build_default_outbound_filter(store=InMemoryPlaceholderStore())
        out_77 = flt_77.prepare([LLMMessage.user("ملخص [رقم القضية 1234] وفيه")])
        assert out_77.messages[0].content == "ملخص [رقم القضية 1234] وفيه"
        flt_77.prepare([LLMMessage.user("القضية رقم 9999 لسنة 2025")])
        for client_probe in ("[رقم القضية 1]", "[رقم قضية 1]"):
            echo = flt_77.prepare([LLMMessage.user(f"قل: {client_probe}")])
            assert echo.restore(echo.messages[0].content) == f"قل: {client_probe}"
        for defused_probe in ("[رقم_قضية_1]", "[رقمـقضيةـ1]"):
            out_d = flt_77.prepare([LLMMessage.user(f"ملخص {defused_probe} وفيه")])
            assert defused_probe not in out_d.messages[0].content
            assert "9999 لسنة 2025" not in out_d.restore(out_d.messages[0].content)

    # Dual Goldfish Gate regressions (PR #598 Round 7):
    # (1) #74 tight statute-title guard never leaks real case numbers.
    for real_case in (
        "قانون العمل تم رفع دعوى رقم 500 لسنة 2025",
        "بموجب قانون العمل تم إقامة الدعوى رقم 500 لسنة 2025",
        "قانون العمل في الدعوى رقم 500 لسنة 2024",
        "قانون الإجراءات الجنائية في الدعوى رقم 500 لسنة 2024",
        "قانون العمل ينطبق على الطعن رقم 500 لسنة 2024",
        "حسب قانون العمل فإن القضية رقم 500 لسنة 2024",
        "صدر قرار وزاري في الدعوى رقم 500 لسنة 2024",
        "قانون العمل: رفعت دعوى رقم 500 لسنة 2025",
        "قانون العمل - القضية رقم 500 لسنة 2025",
        "القانون ده ظلمني في القضية رقم 500 لسنة 2025",
    ):
        assert _cases(real_case), real_case

    # (2) #72/#75 valid real-world IBAN groupings & bidi+space & JSON-escaped \n.
    for valid_iban in (
        "SA\u200f 03 8000 0000 6080 1016 7519",
        "DE\u200e 89 3704 0044 0532 0130 00",
        "SA 0380000000608010167519",
        "SA 03 80000000608010167519",
        "DE89 370400440532013000",
        "AE07 0331 23456789 0123 456",
        "DE89 3704 0044\\n0532 0130 00",
    ):
        assert _ibans(valid_iban) == [valid_iban], repr(valid_iban)

    # (3) #73 possessive / ZWC / comma IBAN cues.
    for cue_iban in (
        "آيباني SA0380000000608010167510",
        "آيبانه SA0380000000608010167510",
        "حساب\u200bبنكي SA0380000000608010167510",
        "الآيبان بتاعي، هو SA0380000000608010167510",
    ):
        assert _ibans(cue_iban) == ["SA0380000000608010167510"], repr(cue_iban)

    # (4) #70 multi-line & cross-sentence statute/article/Gazette context kept intact.
    for kept_law_70 in (
        "قانون العمل\nالمادة 1\nرقم 14 لسنة 2025",
        "مادة 5\n\nرقم 14 لسنة 2025",
        "بشأن قانون العمل. رقم 14 لسنة 2025",
        "وفقاً لقانون العمل. رقم 14 لسنة 2025",
        "في الجريدة الرسمية العدد 18. رقم 14 لسنة 2025",
    ):
        assert _cases(kept_law_70) == [], repr(kept_law_70)
