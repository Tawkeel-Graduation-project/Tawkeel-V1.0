"""Check the case summary against what the client actually said (SCRUM-339).

Code-only and deterministic, so it adds no model call and can be measured
(PRD evaluation: "unsupported-information rate"). For every provided value
and the overview:

- ``unsupported_number``: a number, date or amount in it never appears in the
  client's own words (digits normalized, so "٣٠٠٠" == "3000");
- ``unsupported_month``: a month name in it never appears in the client's
  words (any spelling of the same month counts);
- ``no_source``: a field value with no supporting quote and no word in common
  with anything the client wrote;
- ``mismatch``: niche or urgency contradicts the client's own quotes.

Values the client edited during review are their own statement and are not
checked. Flags are shown to the client only (never to the lawyer: the approved
snapshot doesn't include them) and never block approval; editing a flagged
field clears its flags. Assistant answers never count as the client's words.

Limitation: meaning errors without numbers or months (a wrong party, an
invented name) are not caught; numbers written as words ("تلات تلاف") are
not matched to digits and can cause a false flag.
"""

import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from services.intake.agent import _niche_from_text, _parse_urgency
from services.intake.case_summary import client_messages
from services.intake.evidence import normalize_for_match
from services.intake.fields import ALL_FIELDS, FieldStatus, IntakeField
from services.rag.citations import normalize_digits

VALIDATION_VERSION = "intake-validation-v1"
OVERVIEW_KEY = "overview"
# Words this short are too common to show a value came from the client.
MIN_SOURCE_WORD_CHARS = 3
_STOPWORDS = {
    normalize_for_match(w)
    for w in (
        "على في من الى إلى عن مع هذا هذه ذلك التي الذي كان كانت لم لا ما "
        "و او أو ثم بعد قبل عند حتى كل بين غير ايضا أيضاً هو هي هم انا أنا"
        # Units and time words a value may add around a number the client gave.
        " جنيه جنيها جنيهات دولار يوم ايام أيام اسبوع أسبوع شهر شهور سنة سنه "
        "سنين سنوات الساعة ساعة صباحا صباحاً مساء مساءً حوالي تقريبا تقريباً"
    ).split()
}

_NUMBER = re.compile(r"\d+(?:[.,٫]\d+)*")

# Month spellings (Egyptian/Gregorian and Levantine), grouped by month number.
_MONTHS: dict[int, tuple[str, ...]] = {
    1: ("يناير", "كانون الثاني", "جانفي"),
    2: ("فبراير", "شباط", "فيفري"),
    3: ("مارس", "آذار", "اذار"),
    4: ("أبريل", "ابريل", "إبريل", "نيسان", "افريل"),
    5: ("مايو", "أيار", "ايار", "ماي"),
    6: ("يونيو", "يونيه", "حزيران", "جوان"),
    7: ("يوليو", "يوليه", "تموز", "جويلية"),
    8: ("أغسطس", "اغسطس", "آب", "اب", "أوت"),
    9: ("سبتمبر", "أيلول", "ايلول"),
    10: ("أكتوبر", "اكتوبر", "تشرين الأول", "تشرين الاول"),
    11: ("نوفمبر", "تشرين الثاني"),
    12: ("ديسمبر", "كانون الأول", "كانون الاول", "دجنبر"),
}
# "آب"/"اب" and "ماي" are also everyday words; only match them as whole words
# in longer text when they look like a date ("15 آب"), see _months_in.
_AMBIGUOUS_MONTHS = {normalize_for_match(w) for w in ("آب", "اب", "ماي")}


class Issue(StrEnum):
    UNSUPPORTED_NUMBER = "unsupported_number"
    UNSUPPORTED_MONTH = "unsupported_month"
    NO_SOURCE = "no_source"
    MISMATCH = "mismatch"


def _numbers_in(text: str) -> set[str]:
    """Numbers in raw ``text`` (before punctuation is stripped: "3,000" is one)."""
    out = set()
    for raw in _NUMBER.findall(normalize_digits(text)):
        digits = re.sub(r"[.,٫]", "", raw).lstrip("0") or "0"
        out.add(digits)
    return out


def _months_in(normalized: str) -> set[int]:
    padded = f" {normalized} "
    found = set()
    for month, names in _MONTHS.items():
        for name in names:
            n = normalize_for_match(name)
            if n in _AMBIGUOUS_MONTHS:
                if re.search(rf"\d+ {re.escape(n)}(?: |$)", normalized):
                    found.add(month)
            elif f" {n} " in padded:
                found.add(month)
    return found


_MONTH_WORDS = {
    word
    for names in _MONTHS.values()
    for name in names
    for word in normalize_for_match(name).split()
}


def _content_words(normalized: str) -> set[str]:
    """Words that can show where a value came from.

    Numbers and month names are left out: they are checked exactly instead.
    """
    return {
        w
        for w in normalized.split()
        if len(w) >= MIN_SOURCE_WORD_CHARS
        and w not in _STOPWORDS
        and w not in _MONTH_WORDS
        and not w.isdigit()
    }


class _ClientText:
    """Everything the client wrote, pre-normalized for the checks."""

    def __init__(self, messages: list[str]) -> None:
        normalized = [normalize_for_match(m) for m in messages]
        self.numbers = set().union(*(_numbers_in(m) for m in messages))
        self.months = set().union(*(_months_in(m) for m in normalized))
        self.words = set().union(*(_content_words(m) for m in normalized))


def _flag(issue: Issue, detail: str | None = None) -> dict[str, Any]:
    return {"issue": issue.value, "detail": detail}


def _check_text(text: str, client: _ClientText) -> list[dict[str, Any]]:
    """Numbers and months in ``text`` that the client never wrote."""
    normalized = normalize_for_match(text)
    flags = [
        _flag(Issue.UNSUPPORTED_NUMBER, n)
        for n in sorted(_numbers_in(text) - client.numbers)
    ]
    for month in sorted(_months_in(normalized) - client.months):
        flags.append(_flag(Issue.UNSUPPORTED_MONTH, _MONTHS[month][0]))
    return flags


def _check_classification(
    f: IntakeField, value: str, quotes: list[str]
) -> dict[str, Any] | None:
    """Niche/urgency vs. the client's own quotes for them, if any."""
    said = " ".join(quotes)
    if not said:
        return None
    if f is IntakeField.URGENCY:
        implied = _parse_urgency(said)
        if implied is not None and implied.value != value:
            return _flag(Issue.MISMATCH, implied.value)
    if f is IntakeField.NICHE:
        implied_niche = _niche_from_text(said)
        if implied_niche is not None and implied_niche.value not in (value, "unsure"):
            return _flag(Issue.MISMATCH, implied_niche.value)
    return None


def validate_summary(
    intake: dict[str, Any], client_messages: list[str]
) -> dict[str, Any]:
    """Check every provided value and the overview; return the validation record.

    ``client_messages``: the client's chat questions and intake answers
    (``services.intake.case_summary.client_messages``).
    """
    client = _ClientText(client_messages)
    meta = intake.get("case_summary") or {}
    evidence: dict[str, list[str]] = meta.get("evidence") or {}
    edited = set(meta.get("client_edited") or [])
    flags: dict[str, list[dict[str, Any]]] = {}
    checked = 0

    for f in ALL_FIELDS:
        entry = intake["fields"][f.value]
        if entry["status"] != FieldStatus.PROVIDED.value or f.value in edited:
            continue
        value = str(entry.get("value") or "")
        checked += 1
        quotes = evidence.get(f.value) or []
        if f in (IntakeField.NICHE, IntakeField.URGENCY):
            # Fixed keys the client sees as labels; only check them against
            # what the client said about them.
            found = _check_classification(f, value, quotes)
            field_flags = [found] if found else []
        else:
            field_flags = _check_text(value, client)
            # Only words can show a source; a value made of dates and numbers
            # alone was fully checked above.
            words = _content_words(normalize_for_match(value))
            if not quotes and words and not words & client.words:
                field_flags.append(_flag(Issue.NO_SOURCE))
        if field_flags:
            flags[f.value] = field_flags

    overview = meta.get("overview")
    if overview and OVERVIEW_KEY not in edited:
        checked += 1
        overview_flags = _check_text(overview, client)
        if overview_flags:
            flags[OVERVIEW_KEY] = overview_flags

    return {
        "version": VALIDATION_VERSION,
        "checked_at": datetime.now(UTC).isoformat(),
        "checked": checked,
        "flags": flags,
    }


def validation_audit(validation: dict[str, Any] | None) -> dict[str, Any] | None:
    """Counts for the audit trail and evaluation: field names, never text."""
    if not validation:
        return None
    issues: dict[str, int] = {}
    for field_flags in validation["flags"].values():
        for flag in field_flags:
            issues[flag["issue"]] = issues.get(flag["issue"], 0) + 1
    return {
        "version": validation["version"],
        "checked": validation["checked"],
        "flagged_fields": sorted(validation["flags"]),
        "issues": issues,
    }


def with_validation(
    intake: dict[str, Any], context_messages: list[dict[str, Any]]
) -> dict[str, Any]:
    """A copy of ``intake`` with a fresh ``validation`` record.

    ``context_messages``: the legal chat carried into the intake; only the
    client's own messages there count.
    """
    chat = [
        str(m.get("content") or "") for m in context_messages if m.get("role") == "user"
    ]
    return {
        **intake,
        "validation": validate_summary(intake, client_messages(intake, chat)),
    }
