"""Read the client's budget from the intake's free text (SCRUM-352).

The intake stores the budget as the client wrote it ("حوالي ٥٠٠٠ جنيه",
"من 3000 لـ 6000", "مش عارف"). Code reads it, not an LLM: digits only, Arabic
or Western, with "ألف/آلاف" as x1000. A lone "ألف" (or "لألف") is 1000, so
"من ٥٠٠ إلى ألف" reads as 1000. A range counts as its top end (the most the
client said they can pay). Other number words ("ألفين", "خمسمية") are not
guessed: no number means no budget filter, and the list says so.

When some numbers are marked as money (a currency or "ألف" right after them),
only those count, so a year or a date in the same text is not read as the
budget ("500 جنيه قبل 2027" -> 500).
"""

import re

# Arabic-Indic and Persian digits -> ASCII.
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
# "3,000" / "٣٬٥٠٠" / "5.000": a separator between a digit and exactly three
# digits. ("1.5 ألف" keeps its decimal point: one digit follows.)
_THOUSANDS_SEP = re.compile(r"(?<=\d)[,٬.](?=\d{3}(?!\d))")
_END = r"(?!\w)"  # the word ends here: "ك" in "كل" is not "thousand"
_AMOUNT = re.compile(
    r"(\d+(?:[.٫]\d+)?)\s*"
    rf"(?:(ألف|الف|آلاف|الاف|ألاف|الآف|ألوف|ك|k){_END})?\s*"
    rf"(?:(جنيهات|جنيه|جنية|ج\.\s?م|ج|egp|le){_END})?",
    re.IGNORECASE,
)
# "ألف" with no number before it: one thousand ("إلى ألف", "لألف").
_BARE_THOUSAND = re.compile(r"(?<!\w)ل?(?:ألف|الف)(?!\w)")

# Below this it is a count or a date ("2 جلسات"), not money in EGP; above
# this it is a phone or case number.
MIN_AMOUNT = 50
MAX_AMOUNT = 10_000_000
MAX_TEXT = 500


def parse_budget(text: str | None) -> int | None:
    """The most the client can pay, in EGP, or None when no amount is written."""
    if not text:
        return None
    clean = _THOUSANDS_SEP.sub("", text[:MAX_TEXT].translate(_DIGITS))
    plain: list[int] = []
    money: list[int] = []
    taken: list[tuple[int, int]] = []
    for match in _AMOUNT.finditer(clean):
        number, thousands, currency = match.groups()
        taken.append(match.span())
        value = float(number.replace("٫", "."))
        if thousands:
            value *= 1000
        if not MIN_AMOUNT <= value <= MAX_AMOUNT:
            continue
        (money if thousands or currency else plain).append(int(value))
    for match in _BARE_THOUSAND.finditer(clean):
        if not any(a <= match.start() < b for a, b in taken):  # not "5 ألف"
            money.append(1000)
    amounts = money or plain
    return max(amounts) if amounts else None
