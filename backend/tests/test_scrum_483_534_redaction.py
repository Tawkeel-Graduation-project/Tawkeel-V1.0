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
        "EG3800190005000000002631800020",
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
        for s in detector.detect("EG3800190005000000002631800020")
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
