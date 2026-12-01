"""Is a value the model extracted actually in what the client said? (SCRUM-453)

The intake agent's model fills the form every turn, and that form decides
which question comes next. A small local model invents values (a city copied
from the prompt's example, "لا يوجد" for fields never asked, a budget written
in Chinese) and turns durations into dates ("اخدت اجازة اسبوع" -> "من أسبوع").
Format checks alone let all of that in, so invented values skipped questions.

``grounded`` accepts a value only when the client's own words support it:

- placeholders ("لا يوجد", "غير معروف"...) are never accepted from the model;
  the code records "none" / "don't know" itself from the client's reply;
- letters from scripts other than Arabic and Latin are rejected;
- key dates: every time phrase in the value must be in the client's words with
  its marker ("من أسبوع" needs "من/منذ/قبل اسبوع", "أمس" needs "امبارح/امس"),
  and a bare duration is not a date;
- numbers in the value must appear in the client's words (and are enough on
  their own: "في حدود ٥٠٠٠" -> "5000 جنيه");
- facts (the model's own summary of the story) need a message with real words;
- other text must share at least one real word with the client's words
  (a city or budget the client never mentioned has none).

Matching uses ``normalize_for_match`` (letter forms, digits, punctuation).
"""

from __future__ import annotations

import re
import unicodedata

from services.intake.evidence import normalize_for_match
from services.intake.fields import IntakeField

# Values meaning "nothing / unknown": the model writes these for fields the
# client never mentioned.
_PLACEHOLDER = re.compile(
    r"^(لا ?يوجد|لا شي[ءئ]?|مفيش|معنديش|ليس لدي[^ ]*|غير (معروف|محدد|مذكور|متأكد|"
    r"معلوم|متوفر|متاح)|لا ?(أعرف|اعرف|يعرف|أتذكر|اتذكر)|مش (عارف|معروف|فاكر|"
    r"متأكد)|unknown|n/?a|none|null|nil|-+|—|\?+)[\s.!،]*$",
    re.IGNORECASE,
)

# Words too common to count as evidence on their own.
_STOPWORDS = frozenset(
    normalize_for_match(w)
    for w in (
        "من منذ في على الى إلى عن مع او أو ثم ان أن انا أنا انت هو هي احنا "
        "كان كانت عند عندي اللي التي الذي هذا هذه ده دي كده بس لا مش ما يا "
        "و ف ب ل ال قبل بعد كل اي أي حاجة شيء العمل"
    ).split()
)

_DIGITS = re.compile(r"\d+")

# Time phrases, matched on normalized text. A marker ("من", "منذ", "قبل") plus
# a unit makes a point in time; the same unit without a marker is a duration.
_UNITS = (
    r"(?:\d+\s*)?(?:يوم|يومين|ايام|اسبوع|اسبوعين|اسابيع|شهر|شهرين|شهور|اشهر|"
    r"سنه|سنتين|سنين|سنوات|ساعه|ساعتين|ساعات)"
)
_MARKED = re.compile(rf"(?:من|منذ|قبل)\s+(?:حوالي\s+|تقريبا\s+)?{_UNITS}")
_MARKER_WORDS = frozenset({"من", "منذ", "قبل"})
# Words that name a time by themselves; each set holds equivalent forms.
_ANCHOR_GROUPS: tuple[frozenset[str], ...] = tuple(
    frozenset(normalize_for_match(w) for w in group.split())
    for group in (
        "امبارح امس أمس البارحه",
        "النهارده النهاردة اليوم",
        "اول امبارح أول",
        "الشهر",
        "السنه",
        "الاسبوع",
        "يناير فبراير مارس ابريل أبريل مايو يونيو يوليو اغسطس أغسطس سبتمبر "
        "اكتوبر أكتوبر نوفمبر ديسمبر",
        "السبت الاحد الأحد الاثنين الإثنين التلات الثلاثاء الاربع الأربعاء "
        "الخميس الجمعه",
    )
)


def is_placeholder(value: str) -> bool:
    return bool(_PLACEHOLDER.match(" ".join(value.split())))


def has_foreign_script(value: str) -> bool:
    """Letters from a script other than Arabic or Latin (e.g. "不高")."""
    for char in value:
        if char.isalpha():
            name = unicodedata.name(char, "")
            if not name.startswith(("ARABIC", "LATIN")):
                return True
    return False


def _words(text: str) -> set[str]:
    return {
        w
        for w in normalize_for_match(text).split()
        if len(w) >= 3 and w not in _STOPWORDS and not w.isdigit()
    }


def _shares_a_word(value: str, said: str) -> bool:
    """One real word of ``value`` is in ``said`` (prefixes like ال/و/ب allowed)."""
    said_words = _words(said)
    for v in _words(value):
        for s in said_words:
            if v == s or v in s or s in v:  # roots: "فصل" in "اتفصلت"
                return True
    return False


def _numbers_supported(value: str, said: str) -> bool:
    said_numbers = set(_DIGITS.findall(normalize_for_match(said)))
    return set(_DIGITS.findall(normalize_for_match(value))) <= said_numbers


def _unit_key(phrase: str) -> str:
    """The unit and number of a marked phrase, without its marker."""
    words = phrase.split()
    return " ".join(w for w in words if w not in _MARKER_WORDS | {"حوالي", "تقريبا"})


def _dates_grounded(value: str, said: str) -> bool:
    v, s = normalize_for_match(value), normalize_for_match(said)
    marked_in_value = [_unit_key(m) for m in _MARKED.findall(v)]
    marked_in_said = {_unit_key(m) for m in _MARKED.findall(s)}
    for key in marked_in_value:
        if key not in marked_in_said:
            return False  # e.g. "من أسبوع" when the client only said "اجازة اسبوع"
    value_words, said_words = set(v.split()), set(s.split())
    anchors_ok = True
    found_anchor = False
    for group in _ANCHOR_GROUPS:
        if value_words & group:
            found_anchor = True
            anchors_ok = anchors_ok and bool(said_words & group)
    if not anchors_ok:
        return False
    if marked_in_value or found_anchor or _DIGITS.search(v):
        return True
    # No time phrase we recognise: a bare unit ("اسبوع") is a duration, not a
    # date; anything else must at least use the client's words.
    if re.fullmatch(rf"\s*{_UNITS}\s*", v):
        return False
    return _shares_a_word(value, said)


def grounded(field: IntakeField, value: str, said: list[str]) -> bool:
    """True if the client's words in ``said`` support ``value`` for ``field``.

    Niche and urgency are checked elsewhere (a fixed list, inferred).
    """
    text = " ".join(t for t in said if t)
    if not text.strip() or is_placeholder(value) or has_foreign_script(value):
        return False
    if not _numbers_supported(value, text):
        return False
    if field is IntakeField.KEY_DATES:
        return _dates_grounded(value, text)
    if field is IntakeField.FACTS:
        # The model summarises the story in its own words, so shared words are
        # not required; the client must have said something real, though.
        return bool(_words(text))
    if _DIGITS.search(normalize_for_match(value)):
        return True  # every number in it is the client's ("٥٠٠٠" -> "5000 جنيه")
    return _shares_a_word(value, text)


# --- right words, wrong field (1 Dec, second manual test) ---------------------
#
# One long message ("… معي عقد العمل وخطاب إنهاء الخدمة، والميزانية 500 جنيه
# والأمر عاجل خلال أيام") was split by the model into the wrong fields: the
# budget ended up inside the documents, and "عاجل خلال أيام" became the meeting
# times while urgency stayed empty. Every word was the client's, so
# ``grounded`` let it through; these checks are about which field it is.

# The client says how urgent it is (not a duration from the story).
STATED_URGENCY = re.compile(
    r"(مش مستعجل|غير مستعجل|مش عاجل|غير عاجل|مش ضروري|براحت|مستعجل|عاجل|ضروري|"
    r"حالا|حالًا|فورا|فورًا)"
)
_MONEY = re.compile(r"(ميزاني|جنيه|جنية|أتعاب|اتعاب|فلوس المحامي|\bج\.?م\b)")
# Split a list on commas and on "و" before "ال" ("…، والميزانية 500 جنيه");
# not on every و, which would cut words such as "ورقة".
_PART_SPLIT = re.compile(r"\s*(?:[,،؛;]|\s+و(?=ال))\s*")
# Words that make a value a time to meet ("السبت بعد الظهر", "أي يوم الساعة 5").
_MEETING_WORDS = re.compile(
    r"(السبت|الاحد|الأحد|الاثنين|الإثنين|التلات|الثلاثاء|الاربع|الأربعاء|الخميس|"
    r"الجمعة|الجمعه|صباح|الصبح|مساء|بالليل|الظهر|العصر|الساعة|الساعه|أي وقت|"
    r"اي وقت|أي يوم|اي يوم|ويك ?اند|إجازة|اجازة)"
)


def keep_in_field(field: IntakeField, value: str) -> str | None:
    """``value`` without parts that belong to another field, or None to drop it.

    - documents: parts about money or the budget are removed;
    - preferred times: a statement of urgency ("عاجل خلال أيام") is not a time
      to meet, unless it also names a day or time.
    """
    if field is IntakeField.DOCUMENTS:
        parts = [p for p in _PART_SPLIT.split(value) if p.strip()]
        kept = [p for p in parts if not _MONEY.search(normalize_for_match(p) + " " + p)]
        if len(kept) == len(parts):
            return value
        return "، ".join(p.strip() for p in kept) or None
    if field is IntakeField.PREFERRED_TIMES:
        if STATED_URGENCY.search(value) and not _MEETING_WORDS.search(value):
            return None
    return value
