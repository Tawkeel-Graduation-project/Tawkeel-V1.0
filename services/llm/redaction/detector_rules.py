"""Rule-based PII detector for outbound LLM redaction (SCRUM-483).

Implements ``services.llm.redaction.detector.Detector`` for Egyptian
national IDs, phone numbers, emails, addresses, and named persons.
"""

from __future__ import annotations

import re

from services.llm.redaction.detector import Span
from services.llm.redaction.labels import EntityType
from services.llm.redaction.normalize import to_ascii_digits

# Egyptian National ID: 14 digits starting with 2 (1900s) or 3 (2000s),
# YY MM (01-12) DD (01-31) GG (01-35 or 88) + 5 digits.
_NATIONAL_ID_RE = re.compile(
    r"(?<!\d)"
    r"[23]\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])"
    r"(?:0[1-9]|[12]\d|3[0-5]|88)\d{5}"
    r"(?!\d)"
)

# Egyptian mobile numbers: 010/011/012/015 + 8 digits, optional +20 / 0020 / 20.
_PHONE_RE = re.compile(
    r"(?<!\d)"
    r"(?:(?:\+|00)?20[\s-]?)?0?1[0125](?:[\s-]?\d){8}"
    r"(?!\d)"
)

_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])"
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"(?![A-Za-z0-9._%+-])"
)

# Egyptian street / building / district address phrases.
# Requires a word boundary so words ending in "ش" (e.g. "معاش") never match,
# while still matching "ش " / "ش. " and "قرية", and stops before other PII fields.
_ADDRESS_RE = re.compile(
    r"(?<!\w)"
    r"(?:شارع|ش\.?|طريق|ميدان|حي|قرية|قريه|عمارة|عماره|برج)\s+"
    r"(?:(?!\b(?:وهاتف|وبريد|ورقم|والرقم|والبريد|والهاتف)\b)[^\n،؛.!?@]){3,60}"
)

_HONORIFIC_PERSON_RE = re.compile(
    r"(?<!\w)"
    r"(?:السيد|السيدة|الأستاذ|الأستاذة|الاستاذ|الاستاذة|أ\.|Mr\.?|Mrs\.?|Ms\.?|Dr\.?)"
    r"(?:\s*/\s*|\s*:\s*|\s+)"
    r"(?P<name>[A-Za-z\u0621-\u064A]{2,}(?:\s+[A-Za-z\u0621-\u064A]{2,}){0,3})"
)

_ROLE_PERSON_RE = re.compile(
    r"(?<!\w)"
    r"(?:اسم\s+الموكل|الموكل|المدعى\s+عليه|المدعي\s+عليه|المدعي|المتهم|الشاهد|المحامي)"
    r"(?:\s*/\s*|\s*:\s*|\s+)"
    r"(?P<name>[A-Za-z\u0621-\u064A]{2,}(?:\s+[A-Za-z\u0621-\u064A]{2,}){0,3})"
)

_NON_NAME_WORDS: frozenset[str] = frozenset(
    {
        "رقمه",
        "رقم",
        "القومي",
        "هاتف",
        "هاتفه",
        "وهاتف",
        "بريد",
        "بريده",
        "وبريد",
        "عنوان",
        "عنوانه",
        "وعنوانه",
        "في",
        "من",
        "إلى",
        "الى",
        "على",
        "عن",
        "مع",
        "ضد",
        "أن",
        "ان",
        "إن",
        "الذي",
        "التي",
        "تقديم",
        "طلب",
        "يريد",
        "يعمل",
        "يسكن",
        "يقيم",
        "لديه",
        "حيث",
        "قد",
        "لم",
        "لا",
        "هل",
        "ما",
        "يقدم",
        "رفع",
        "قدم",
        "حضر",
        "قال",
        "ذكر",
        "طالب",
        "يدعي",
        "أنكر",
        "اعترف",
        "بموجب",
        "بحسب",
        "وفقا",
        "وفقاً",
        "أمام",
        "لدى",
        "يمثل",
        "أقام",
        "وقع",
        "استلم",
        "دفع",
        "عليه",
        "عليها",
    }
)


def _trim_person_name(raw_name: str, base_start: int) -> tuple[int, int, str] | None:
    """Stop name capture at non-name Arabic stopwords; allow 1+ word after prefix."""
    words = list(re.finditer(r"[A-Za-z\u0621-\u064A]{2,}", raw_name))
    kept: list[re.Match[str]] = []
    for w in words:
        if w.group(0) in _NON_NAME_WORDS:
            break
        kept.append(w)
    if not kept:
        return None
    rel_start = kept[0].start()
    rel_end = kept[-1].end()
    return base_start + rel_start, base_start + rel_end, raw_name[rel_start:rel_end]


class RuleBasedDetector:
    """Detects PII spans in Arabic and English legal text."""

    def detect(self, text: str) -> list[Span]:
        """Return all detected identifier spans in ``text``."""
        if not isinstance(text, str):
            raise TypeError("Input text must be a string")

        norm = to_ascii_digits(text)
        spans: list[Span] = []

        for m in _NATIONAL_ID_RE.finditer(norm):
            spans.append(
                Span(
                    entity_type=EntityType.NATIONAL_ID,
                    start=m.start(),
                    end=m.end(),
                    text=text[m.start() : m.end()],
                )
            )

        for m in _PHONE_RE.finditer(norm):
            digits = re.sub(r"\D", "", m.group(0))
            if len(digits) in (10, 11, 12, 13, 14, 15):
                spans.append(
                    Span(
                        entity_type=EntityType.PHONE,
                        start=m.start(),
                        end=m.end(),
                        text=text[m.start() : m.end()],
                    )
                )

        for m in _EMAIL_RE.finditer(text):
            spans.append(
                Span(
                    entity_type=EntityType.EMAIL,
                    start=m.start(),
                    end=m.end(),
                    text=text[m.start() : m.end()],
                )
            )

        for m in _ADDRESS_RE.finditer(norm):
            raw = m.group(0).rstrip()
            end = m.start() + len(raw)
            if end > m.start():
                spans.append(
                    Span(
                        entity_type=EntityType.ADDRESS,
                        start=m.start(),
                        end=end,
                        text=text[m.start() : end],
                    )
                )

        for pattern in (_HONORIFIC_PERSON_RE, _ROLE_PERSON_RE):
            for m in pattern.finditer(text):
                trimmed = _trim_person_name(m.group("name"), m.start("name"))
                if trimmed is not None:
                    start, end, val = trimmed
                    spans.append(
                        Span(
                            entity_type=EntityType.PERSON,
                            start=start,
                            end=end,
                            text=val,
                        )
                    )

        return spans
