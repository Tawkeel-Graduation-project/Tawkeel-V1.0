"""Match summary evidence quotes against what the client actually wrote.

Used by summary generation (SCRUM-338) to decide whether a newly filled field
is supported, and by summary validation (SCRUM-339) to flag mismatches.

Matching is forgiving on spelling variants that small models and clients
both produce (diacritics, alef/ya/ta-marbuta forms, tatweel, Arabic-Indic
digits, punctuation, spacing), but never on wording: the quote's words must
appear, in order, in one of the client's own messages.
"""

import re

from services.rag.citations import normalize_digits

# Shortest quote that counts as evidence: one or two short words prove little.
MIN_QUOTE_CHARS = 3

_DIACRITICS = re.compile(r"[ؐ-ًؚ-ٰٟۖ-ۭـ]")
_PUNCTUATION = re.compile(r"[^\w\s]|_")
_LETTER_MAP = str.maketrans(
    {"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي"}
)


def normalize_for_match(text: str) -> str:
    """Lower-noise form of Arabic text for evidence matching."""
    text = normalize_digits(text or "")
    text = _DIACRITICS.sub("", text).translate(_LETTER_MAP).lower()
    text = _PUNCTUATION.sub(" ", text)
    return " ".join(text.split())


def quote_in_messages(quote: str, messages: list[str]) -> bool:
    """True if ``quote`` appears (normalized) inside one of ``messages``."""
    needle = normalize_for_match(quote)
    if len(needle) < MIN_QUOTE_CHARS:
        return False
    padded = f" {needle} "
    return any(padded in f" {normalize_for_match(m)} " for m in messages)
