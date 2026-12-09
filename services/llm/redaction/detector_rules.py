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

# Egyptian mobile numbers: 010/011/012/015 + 8 digits, optional +20 / 0020.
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
_ADDRESS_RE = re.compile(
    r"(?:شارع|ش\.?|طريق|ميدان|حي|قرية|عمارة|برج)\s+"
    r"[^\n،؛.!?]{3,60}"
)

# Contextual person-name phrases (Arabic honorifics/roles and English titles).
_PERSON_RE = re.compile(
    r"(?:السيد|السيدة|الأستاذ|الأستاذة|الموكل|المدعي|المدعى عليه|المتهم|الشاهد|المحامي|"
    r"Mr\.?|Mrs\.?|Ms\.?|Dr\.?)"
    r"(?:\s*/\s*|\s*:\s*|\s+)"
    r"(?P<name>[A-Za-z\u0621-\u064A]{2,}(?:\s+[A-Za-z\u0621-\u064A]{2,}){1,3})"
)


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
            if len(digits) in (10, 11, 12, 14):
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
            spans.append(
                Span(
                    entity_type=EntityType.ADDRESS,
                    start=m.start(),
                    end=m.end(),
                    text=text[m.start() : m.end()],
                )
            )

        for m in _PERSON_RE.finditer(text):
            start, end = m.span("name")
            spans.append(
                Span(
                    entity_type=EntityType.PERSON,
                    start=start,
                    end=end,
                    text=text[start:end],
                )
            )

        return spans
