"""When two spellings are the same value (SCRUM-532).

``normalize`` gives the form two values are compared in: trimmed, spaces
collapsed, Arabic letter variants folded (أ/إ/آ -> ا, ة -> ه, ى -> ي),
tashkeel and tatweel removed, Arabic-Indic digits as 0-9. Phone numbers and
national IDs keep their digits only, e-mails are lower-cased.

``lookup_key`` is what the database stores to find a value again without
keeping the normalised text in the clear.
"""

from __future__ import annotations

import hashlib
import re

from services.llm.redaction.labels import EntityType

_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_LETTERS = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي"})
# Tashkeel (harakat, tanween, shadda, sukun, dagger alef) and tatweel.
_MARKS = re.compile("[ً-ٰٟـ]")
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
    return text


def lookup_key(entity_type: EntityType, value: str) -> str:
    """SHA-256 of the normalised value, hex (64 chars).

    SCRUM-534 should make this an HMAC with a server-side key: phone numbers
    and national IDs have few possible values, so a plain hash of one can be
    found by trying them all. Changing it here changes it everywhere; existing
    rows then need their key recomputed (or the table emptied).
    """
    return hashlib.sha256(normalize(entity_type, value).encode("utf-8")).hexdigest()
