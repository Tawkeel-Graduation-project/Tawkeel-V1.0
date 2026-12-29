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
_INVISIBLE = re.compile(r"[\u200b-\u200f\u061c\ufeff]")
_DIGIT_ONLY = frozenset({EntityType.PHONE, EntityType.NATIONAL_ID})
_MID_COURT_KW = (
    r"(?:ال)?(?:جنح|جنايات|عمال|عماليه|عمالي|مدني|اداري|اسره|تجاري|مستانف"
    r"|جزئيه|جزئي|كليه|كلي|اقتصاديه|اقتصادي|نقض|احوال|شرعي|اموال"
    r"|تنفيذ|قسم|مركز|نقطه|بندر|شرطه|محكمه|نيابه|دائره|شخصيه)"
)
_MID_COURT_OPT = (
    rf"(?:\s+{_MID_COURT_KW}"
    rf"(?:\s+(?!(?:ل?سنه|عام|قانون|ماده)\b)[\u0621-\u064a0-9]+){{0,4}})?"
)
_CASE_YEAR_NORM_RE = re.compile(
    rf"^(\d{{1,7}}(?:/\d{{1,7}})?){_MID_COURT_OPT}"
    r"\s*(?:ل?(?:سنه|عام))\s*(\d{2,4})(?:\s*(ق|(?:ال)?قضائيه))?$"
)
_CASE_SLASH_NORM_RE = re.compile(r"^(\d{1,7}(?:/\d{1,7})?)[/\-\u2013\\](\d{1,4})$")
_CASE_COORD_YEAR_NORM_RE = re.compile(
    r"^(\d{1,7}(?:/\d{1,7})?(?:\s*(?:و|،)\s*\d{1,7}(?:/\d{1,7})?)+)"
    r"\s*(?:ل?(?:سنه|عام))\s*(\d{2,4})(?:\s*(ق|(?:ال)?قضائيه))?$"
)
_CASE_COORD_SLASH_NORM_RE = re.compile(
    r"^(\d{1,7}(?:[/\-]\d{1,7})?(?:\s*(?:و|،)\s*\d{1,7}(?:[/\-]\d{1,7})?)+)"
    r"\s*[/\-\u2013\\]\s*(\d{2,4})$"
)
_COORD_SEP_RE = re.compile(r"\s*([و،])\s*")


def to_ascii_digits(text: str) -> str:
    return text.translate(_DIGITS)


def normalize(entity_type: EntityType, value: str) -> str:
    cleaned = _INVISIBLE.sub("", to_ascii_digits(value))
    text = _MARKS.sub("", cleaned).translate(_LETTERS)
    text = " ".join(text.split())
    if entity_type in _DIGIT_ONLY:
        digits = re.sub(r"\D", "", text)
        return digits or text
    if entity_type is EntityType.EMAIL:
        return text.casefold()
    if entity_type is EntityType.IBAN:
        return re.sub(r"[^A-Za-z0-9]+", "", text).upper()
    if entity_type is EntityType.CASE_NUMBER:
        text = re.sub(r"[\(\)\[\]]", " ", text)
        text = " ".join(text.split())
        collapsed = re.sub(r"\\+", r"\\", re.sub(r"\s*([/\-\u2013\\])\s*", r"\1", text))
        m = _CASE_YEAR_NORM_RE.match(collapsed)
        if m is not None:
            num, yr, jud = m.groups()
            return f"{num} لسنه {yr} ق" if jud else f"{num} لسنه {yr}"
        m_slash = _CASE_SLASH_NORM_RE.match(collapsed)
        if m_slash is not None:
            a_str, b_str = m_slash.groups()
            is_a_year = (
                len(a_str) == 4 and a_str.isdigit() and 1900 <= int(a_str) <= 2099
            )
            is_b_year = (
                len(b_str) == 4 and b_str.isdigit() and 1900 <= int(b_str) <= 2099
            )
            if is_b_year and not is_a_year:
                return f"{a_str} لسنه {b_str}"
            if len(b_str) == 2 and not is_a_year:
                return f"{a_str} لسنه {b_str}"
            if is_a_year and not is_b_year and len(b_str) != 2:
                return f"{b_str} لسنه {a_str}"
            return collapsed
        m_coord = _CASE_COORD_YEAR_NORM_RE.match(collapsed)
        if m_coord is not None:
            nums, yr, jud = m_coord.groups()
            nums_canon = _COORD_SEP_RE.sub(
                lambda sm: " و " if sm.group(1) == "و" else "، ", nums.strip()
            )
            return f"{nums_canon} لسنه {yr} ق" if jud else f"{nums_canon} لسنه {yr}"
        m_coord_slash = _CASE_COORD_SLASH_NORM_RE.match(collapsed)
        if m_coord_slash is not None:
            nums, yr = m_coord_slash.groups()
            nums_canon = _COORD_SEP_RE.sub(
                lambda sm: " و " if sm.group(1) == "و" else "، ", nums.strip()
            )
            return f"{nums_canon} لسنه {yr}"
        return collapsed
    return text


def lookup_key(entity_type: EntityType, value: str) -> str:
    """HMAC-SHA256 of the normalised value with a server-side key (SCRUM-534)."""
    return hmac_lookup_key(entity_type.value, normalize(entity_type, value))
