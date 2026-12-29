"""When two spellings are the same value (SCRUM-532).

``normalize`` gives the form two values are compared in: trimmed, spaces
collapsed, Arabic letter variants folded (أ/إ/آ -> ا, ة -> ه, ى -> ي),
tashkeel and tatweel removed, Arabic-Indic digits as 0-9. Phone numbers and
national IDs keep their digits only, e-mails are lower-cased.

``lookup_key`` is what the database stores to find a value again without
keeping the normalised text in the clear.
"""

from __future__ import annotations

import re

from services.llm.redaction.crypto import hmac_lookup_key
from services.llm.redaction.labels import EntityType

_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_LETTERS = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي"})
# Tashkeel (harakat, tanween, shadda, sukun, dagger alef) and tatweel.
_MARKS = re.compile("[ً-ٰٟـ]")
CAR_PLATE_SEP_CLASS = (
    r"[\u064b-\u065f\u0670\u0640 \t\u00a0\u200b-\u200f\u061c\ufeff"
    r"\u202a-\u202e\u2060\u2066-\u2069\-\.\r\n/]"
)
VEHICLE_NOUN_RE_FRAG = (
    r"(?:لوحت(?:ي|ى|ه|ها|نا|ك)|نمرت(?:ي|ى|ه|ها|نا|ك)"
    r"|(?:ال)?لوح[ةه]|(?:ال)?نمر[ةه]"
    r"|عربيت(?:ي|ى|ه|ها|نا|ك)|(?:ال)?عربي[ةه]"
    r"|سيارت(?:ي|ى|ه|ها|نا|ك)|(?:ال)?سيار[ةه]"
    r"|(?:ال)?ميكروباص)"
)
CAR_PLATE_STRIP_RE = re.compile(rf"(?:{CAR_PLATE_SEP_CLASS}|\\[nrt])+")
_CAR_PLATE_DIGITS_FIRST_RE = re.compile(r"^(\d{3,4})([^\d]+)$")
_DIGIT_ONLY = frozenset({EntityType.PHONE, EntityType.NATIONAL_ID})


def to_ascii_digits(text: str) -> str:
    return text.translate(_DIGITS)


def normalize(entity_type: EntityType, value: str) -> str:
    text = _MARKS.sub("", to_ascii_digits(value)).translate(_LETTERS)
    text = " ".join(text.split())
    if entity_type in _DIGIT_ONLY:
        digits = re.sub(r"\D", "", text)
        return digits or text
    if entity_type is EntityType.EMAIL:
        return text.casefold()
    if entity_type is EntityType.CAR_PLATE:
        compact = CAR_PLATE_STRIP_RE.sub("", text)
        m = _CAR_PLATE_DIGITS_FIRST_RE.fullmatch(compact)
        if m is not None:
            return m.group(2) + m.group(1)
        return compact
    return text


def lookup_key(entity_type: EntityType, value: str) -> str:
    """HMAC-SHA256 of the normalised value with a server-side key (SCRUM-534)."""
    return hmac_lookup_key(entity_type.value, normalize(entity_type, value))
