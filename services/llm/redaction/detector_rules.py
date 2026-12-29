"""Rule-based PII detector for outbound LLM redaction (SCRUM-481, SCRUM-483).

Implements ``services.llm.redaction.detector.Detector`` for Egyptian
national IDs, mobile and landline phone numbers, emails, addresses,
car plates, and named persons.
"""

from __future__ import annotations

import bisect
import itertools
import re

from services.llm.redaction.detector import Span
from services.llm.redaction.labels import EntityType
from services.llm.redaction.normalize import to_ascii_digits

_AR_LETTER = r"\u0621-\u063F\u0641-\u064A"
_AR_MARKS_RE = re.compile(r"[\u064b-\u065f\u0670\u0640]+")
_AR_MARK_RUN = r"[\u064b-\u065f\u0670\u0640]{0,3}"
_ARABIC_FOLD = str.maketrans(
    {"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي"}
)


def _fold_word(word: str) -> str:
    return _AR_MARKS_RE.sub("", word).translate(_ARABIC_FOLD).casefold()


# Egyptian National ID: 14 digits starting with 2 (1900s) or 3 (2000s),
# YY MM (01-12) DD (01-31) GG (01-35 or 88) + 5 digits.
_NATIONAL_ID_RE = re.compile(
    r"(?<!\d)"
    r"[23]\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])"
    r"(?:0[1-9]|[12]\d|3[0-5]|88)\d{5}"
    r"(?!\d)"
)

# Egyptian mobile numbers (010/011/012/015 + 8 digits, optional +20/0020/020/20)
# and landlines (02 + 8 digits, 03/013/04x/05x/06x/08x/09x + 7 digits,
# optional +20/0020/020 or parenthesized area code like (02)).
_PH_SP = r"[ \t\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]"
_PH_DASH = r"[\-\u2010-\u2014]"
_PH_SP_DASH = (
    rf"(?:{_PH_SP}{{1,3}}(?:{_PH_DASH}{_PH_SP}{{0,3}})?|{_PH_DASH}{_PH_SP}{{0,3}})"
)
_PHONE_DELIM = (
    rf"(?:{_PH_SP}{{1,3}}(?:{_PH_DASH}{_PH_SP}{{0,3}})?|"
    rf"{_PH_DASH}{_PH_SP}{{0,3}}|\r?\n{_PH_SP}{{0,2}}|[./])?"
)
_LANDLINE_DELIM = rf"(?:{_PH_SP_DASH}|\r?\n{_PH_SP}{{0,2}}|[./])?"
_MOBILE_PHONE_RE = (
    rf"(?:(?:(?:\+|00|0)?20{_PHONE_DELIM})?01[0125](?:{_PHONE_DELIM}\d){{8}}"
    rf"|(?:\+|00|0)?20{_PHONE_DELIM}1[0125](?:{_PHONE_DELIM}\d){{8}}"
    rf"|1[0125](?:{_PH_SP_DASH}\d{{4}}{_PH_SP_DASH}\d{{4}}"
    rf"|{_PH_SP_DASH}\d{{3}}{_PH_SP_DASH}\d{{5}}|\d{{8}}))"
)
_ISO_DATE_RE = re.compile(
    r"(?<!\d)(?:19|20)\d{2}[-/.](?:0[1-9]|1[0-2])[-/.](?:0[1-9]|[12]\d|3[01])(?!\d)"
)
_PHONE_NON_PHONE_REF_BEFORE_RE = re.compile(
    r"(?:الرقم[ \t\u00a0]+الضريبي"
    r"|رقم[ \t\u00a0]+(?:ال)?(?:فاتور[ةه]|سجل(?:\s+التجاري)?|قضي[ةه]|دعو[ىي]"
    r"|محضر|ايصال|إيصال|ملف|طلب|عقد|شيك|حساب)"
    r"|(?:ال)?(?:فاتور[ةه]|قضي[ةه]|دعو[ىي]|محضر|ايصال|إيصال|ملف|طلب|عقد|شيك"
    r"|حساب|سجل(?:\s+التجاري)?)[ \t\u00a0]+رقم"
    r"|(?:ال)?(?:مواد|ماد[ةه]|بنود|بند))"
    r"[ \t\u00a0:]*$"
)
_PHONE_CURRENCY_AFTER_RE = re.compile(
    r"^[ \t\u00a0]*(?:جنيه|جنيها|الف|ألف|مليون|مليار)(?!\w)"
)
_LANDLINE_CC = rf"(?:(?:\+|00|0)20{_LANDLINE_DELIM}|20{_PH_SP}{{1,3}})"
_LANDLINE_AREA_8 = r"(?:2|\(0?2\))"
_LANDLINE_AREA_7 = r"(?:3|13|[45689]\d|\(0?(?:3|13|[45689]\d)\))"
_LANDLINE_SUB_8 = (
    rf"(?:\d{{8}}|\d{{4}}{_LANDLINE_DELIM}\d{{4}}"
    rf"|\d{{3}}{_LANDLINE_DELIM}\d{{3}}{_LANDLINE_DELIM}\d{{2}})"
)
_LANDLINE_SUB_7 = (
    rf"(?:\d{{7}}|\d{{3}}{_LANDLINE_DELIM}\d{{4}}|\d{{4}}{_LANDLINE_DELIM}\d{{3}})"
)
_LANDLINE_PHONE_RE = (
    rf"(?:(?:{_LANDLINE_CC}0?|0)"
    rf"(?:{_LANDLINE_AREA_8}(?:{_LANDLINE_DELIM}\d){{8}}"
    rf"|{_LANDLINE_AREA_7}(?:{_LANDLINE_DELIM}\d){{7}})"
    rf"|\(02\){_LANDLINE_DELIM}{_LANDLINE_SUB_8}"
    rf"|\(0(?:3|13|[45689]\d)\){_LANDLINE_DELIM}{_LANDLINE_SUB_7})"
)
# Apply the ":\d" time guard ONLY to landlines so "01012345678:10" still matches.
_PHONE_RE = re.compile(
    rf"(?<!\d)(?:{_MOBILE_PHONE_RE}(?!\d)|{_LANDLINE_PHONE_RE}(?!(?:\d|:\d)))"
)
_DATE_FULL_RE = re.compile(
    r"^(?:0?[1-9]|[12]\d|3[01])[./\-](?:0?[1-9]|1[0-2])[./\-](?:19|20)\d{2}\b"
)
_DATE_TAIL_RE = re.compile(r"^(?:0?[1-9]|1[0-2])[./\-](?:19|20)\d{2}\b")
_DAY_PREFIX_RE = re.compile(r"(?<!\d)(?:0?[1-9]|[12]\d|3[01])[./\-]$")

# Matches standard and punycode-TLD emails (e.g. xn--wgbh1c, the encoded form
# of .مصر; raw Arabic-script domains like info@موقع.مصر are not yet matched).
# Keeps domain labels permissive so mistyped domains (hala@example..com,
# hala@-example.com) still fail closed, and stops cleanly before sentence
# punctuation, trailing non-TLD suffixes (.1, .2024, digits on standard TLDs),
# or adjacent separators (-, +, _, %). Punycode TLDs keep digits/hyphens unless
# they encroach on a following email address.
_EMAIL_DOMAIN_TLD_RE = re.compile(
    r"[A-Za-z0-9.-]+\."
    r"(?:[Xx][Nn]--[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?![A-Za-z0-9])"
    r"|(?![Xx][Nn]--)[A-Za-z]{2,}(?![A-Za-z]))"
)
_EMAIL_TLD_RE = re.compile(
    r"[Xx][Nn]--[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"|(?![Xx][Nn]--)[A-Za-z]{2,}"
)
_EMAIL_LOCAL_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._%+-"
)
_EMAIL_EDGE_CHARS = "._%+-"


def _punycode_dash_split(norm: str, start: int, end: int) -> int | None:
    """Return the rightmost valid ``-`` split inside a punycode label in O(N),
    never cutting inside ``xn--`` or after a consecutive ``-``."""
    if end - start < 6 or norm[start : start + 4].lower() != "xn--":
        return None
    if not (norm[start + 4].isascii() and norm[start + 4].isalnum()):
        return None
    last_valid: int | None = None
    for i in range(start + 5, end):
        ch = norm[i]
        if ch == "-":
            if norm[i - 1] != "-":
                last_valid = i
        elif not (ch.isascii() and ch.isalnum()):
            return None
    return last_valid


def _trim_before_next_email(
    norm: str, dom_start: int, dom_end: int, next_at: int
) -> int:
    """When a greedy domain match reaches into the next email's local part,
    step back to the rightmost valid TLD boundary (`.` or punycode `-`)."""
    if dom_end < next_at and norm[dom_end] in _EMAIL_EDGE_CHARS:
        return dom_end
    if not all(ch in _EMAIL_LOCAL_CHARS for ch in norm[dom_end:next_at]):
        return dom_end
    # Never strip a valid TLD when the following '@' is a handle, not an email.
    if _EMAIL_DOMAIN_TLD_RE.match(norm, next_at + 1) is None:
        return dom_end

    # First check a trailing punycode TLD for hyphen-joined local parts
    # (e.g. user@example.xn--wgbh1c-c@d.com) without cutting inside "xn--".
    last_dot = norm.rfind(".", dom_start, dom_end)
    if last_dot != -1:
        dash = _punycode_dash_split(norm, last_dot + 1, dom_end)
        if dash is not None:
            return dash

    # Otherwise walk dot boundaries right-to-left checking only the single
    # label before each dot so total time stays O(N).
    sep = last_dot
    while sep > dom_start:
        prev_dot = norm.rfind(".", dom_start, sep)
        if prev_dot == -1:
            break
        label = norm[prev_dot + 1 : sep]
        if _EMAIL_TLD_RE.fullmatch(label):
            return sep
        dash = _punycode_dash_split(norm, prev_dot + 1, sep)
        if dash is not None:
            return dash
        sep = prev_dot
    return last_dot if dom_end == next_at and last_dot != -1 else dom_end


def _find_emails(norm: str, text: str) -> list[Span]:
    """Linear-time email scanner anchored on ``@`` (handles joined addresses
    and Arabic-Indic local-part digits via ``norm`` while slicing ``text``)."""
    spans: list[Span] = []
    pos = 0
    prev_end = 0
    while True:
        at = norm.find("@", pos)
        if at == -1:
            break
        pos = at + 1
        local_start = at
        while local_start > prev_end and norm[local_start - 1] in _EMAIL_LOCAL_CHARS:
            local_start -= 1
        while local_start < at and norm[local_start] in _EMAIL_EDGE_CHARS:
            local_start += 1
        if local_start == at:
            continue
        dom = _EMAIL_DOMAIN_TLD_RE.match(norm, at + 1)
        if dom is None:
            continue
        end = dom.end()
        next_at = norm.find("@", at + 1)
        if next_at != -1 and end <= next_at:
            end = _trim_before_next_email(norm, at + 1, end, next_at)
        spans.append(
            Span(
                entity_type=EntityType.EMAIL,
                start=local_start,
                end=end,
                text=text[local_start:end],
            )
        )
        prev_end = end
        pos = end
    return spans


# Egyptian license plates: 2-3 Arabic letters separated by spaces/delimiters
# or invisible bidi/zero-width chars + 3-4 digits (tatweel \u0640 excluded),
# plus compact 2-3 letters directly following an explicit vehicle/plate cue.
_PLATE_INV = (
    r"[\u064b-\u065f\u0670\u200b-\u200f\u061c\ufeff\u202a-\u202e\u2060\u2066-\u2069]*"
)
_PLATE_INV_ONLY = r"[\u200b-\u200f\u061c\ufeff\u202a-\u202e\u2060\u2066-\u2069]+"
_PLATE_INV_ANY_RE = re.compile(_PLATE_INV_ONLY)
_PLATE_LET = rf"[{_AR_LETTER}]\u0640{{0,3}}"
_PLATE_WS = r"[ \t\u00a0\-/\.\r\n]+"
_PLATE_SEP = rf"(?:{_PLATE_INV}{_PLATE_WS}{_PLATE_INV}|{_PLATE_INV_ONLY})"
_CAR_PLATE_RE = re.compile(
    rf"(?:(?<![^\W_])|(?<=(?<![^\W_])و)|(?<=(?<![^\W_])ف)(?!ي(?![{_AR_LETTER}])))"
    rf"(?P<letters>{_PLATE_LET}(?:{_PLATE_SEP}{_PLATE_LET}){{1,2}})"
    rf"{_PLATE_INV}(?P<sep>{_PLATE_WS}{_PLATE_INV})?(?P<digits>\d{{3,4}})(?!\d)"
)
_CAR_PLATE_REV_RE = re.compile(
    rf"(?<!\d)(?P<digits>\d{{3,4}}){_PLATE_WS}"
    rf"(?P<letters>{_PLATE_LET}(?:{_PLATE_SEP}{_PLATE_LET}){{1,2}})"
    rf"(?![{_AR_LETTER}])"
)
_PLATE_ABBREV_BLOCK = frozenset(
    {"جم", "قم", "قع", "سص", "صب", "قش", "بو", "شمم", "ذمم", "شذم", "مو"}
)
_PLATE_NON_VEHICLE_BEFORE_RE = re.compile(
    r"(?<!\w)(?:مبلغ|سعر|ثمن|قيم[ةه]|اجر|أجر|مرتب|بين|سن[ةه]|عام)[ \t\u00a0:]*$"
)
_PLATE_CURRENCY_AFTER_RE = re.compile(
    r"^[ \t\u00a0]*(?:جنيه|جنيها|الف|ألف|مليون|دولار|ريال)(?!\w)"
)
_VEHICLE_CUE_PREFIX_RE = re.compile(
    r"(?<!\w)(?:(?:ال)?لوح[ةه]|(?:ال)?نمر[ةه]|عربيت[يى]|(?:ال)?عربي[ةه]"
    r"|سيارت[يى]|(?:ال)?سيار[ةه]|(?:ال)?ميكروباص)"
    r"(?:[ \t\u00a0]+(?:نقل|ملاكي|اجرة|أجرة|تاكسي))?"
    r"(?:[ \t\u00a0]+رقم)?[ \t\u00a0:]*$"
)
_LEGAL_REF_BEFORE_PLATE_RE = re.compile(
    r"(?<!\w)(?:ال)?(?:ماد[ةه]|مادتين|مواد|بند|بندين|بنود|فقر[ةه]|فقرتين|فقرات"
    r"|قسم|اقسام|أقسام|جدول|جداول|ملحق|ملاحق|شرط|شروط|فصل|فصول|باب|ابواب|أبواب"
    r"|قانون|لسن[ةه])"
    r"(?:[ \t\u00a0]+\d{1,4}(?:[ \t\u00a0]*(?:[-–،,])?[ \t\u00a0]*\d{1,4})*)?"
    r"(?:[ \t\u00a0]+مكرر)?[ \t\u00a0:]*$"
)
_NON_PLATE_WORDS = (
    r"رقم|عام|سنة|سنه|نوع|لون|موديل|طراز|أجرة|اجرة"
    r"|نقل|جيب|دفع|خط|فان|ربع|نص|في|من|على|علي|عن|كل|ده|دي|له|لها|مع|بس|مش|حد|بها|او|أو|لا|ما|تم"
    r"|هو|هي|هم|كان|لم|لن|لو|هل|قد"
    r"|كيا|لادا|فورد|فيات|اوبل|أوبل|بايك|شيري|ميني|اودي|أودي|بولو|جولف|صني|جاك|بنز"
    r"|منذ|قبل|بعد|حتى|حتي|خلال|نحو|حول|فوق|تحت|بين|عند|لدى|لدي|الى|إلى"
    r"|بلا|دون|غير|سوى|سوي|نفس|ذات|بعض|عدة|عده|جديد|قديم|ملاكي|تاكسي|خاص"
    r"|عقد|بيع|شراء|ثمن|سعر|قسط|مبلغ|الف|ألف|الاف|آلاف|مليون|جنيه|جنيها|شهر|يوم|ساعه|ساعة"
    r"|دقيقه|دقيقة|متر|كيلو|كم|شقه|شقة|دور|عماره|عمارة|طابق|ماده|مادة|بند|فقره|فقرة|عامل|موظف"
    r"|عمل|شغل|مصر|اسم|بي|ام|جي|ومن"
)
_PLATE_CUE_GAP = (
    r"[ \t\u00a0\u200b-\u200f\u061c\ufeff\u202a-\u202e\u2060\u2066-\u2069]*"
)
_CAR_PLATE_CUE_RE = re.compile(
    r"(?<!\w)(?:رقم[ \t\u00a0]{1,16})?"
    r"(?:(?:ال)?لوح[ةه]|(?:ال)?نمر[ةه]|عربيت[يى]|(?:ال)?عربي[ةه]"
    r"|سيارت[يى]|(?:ال)?سيار[ةه]|(?:ال)?ميكروباص)"
    r"(?:[ \t\u00a0]{1,16}(?:نقل|ملاكي|أجرة|اجرة|تاكسي))?"
    r"(?:[ \t\u00a0]{1,16}رقم)?"
    r"(?:[ \t\u00a0]{1,16}|[ \t\u00a0]{0,16}:[ \t\u00a0]{0,16})"
    rf"(?:(?P<plate>(?!(?:{_NON_PLATE_WORDS})(?![{_AR_LETTER}]))"
    rf"{_PLATE_LET}(?:{_PLATE_INV}(?:[ \t\u00a0\.]{_PLATE_INV})?{_PLATE_LET}){{1,2}}"
    rf"{_PLATE_CUE_GAP}\d{{3,4}}(?!\d))"
    rf"|(?P<plate_rev>\d{{3,4}}{_PLATE_CUE_GAP}"
    rf"(?!(?:{_NON_PLATE_WORDS})(?![{_AR_LETTER}]))"
    rf"(?:{_PLATE_LET}){{2,3}}(?![{_AR_LETTER}])))"
)

# Neutralize idioms containing "طريق" ("عن طريق" = via, "سلوك طريق" = pursue a path)
# with equal-length Arabic semicolons so offsets stay 1-to-1 and any preceding
# address terminates cleanly before the idiom.
_AN_TAREEQ_RE = re.compile(r"(?<!\w)(?:[وف]?عن|سلوك)[ \t\u00a0]+طريق(?!\w)")

# Egyptian street / building / district address phrases.
# Requires a word boundary so words ending in "ش" (e.g. "معاش") never match,
# while still matching "ش " / "ش. " / "ش.النصر", leading building numbers,
# digit-leading street names ("شارع 26 يوليو", "شارع 9"), "قرية", "حى", and
# "المنطقة". Comma- and newline-separated continuations are appended in Python.
_ADDRESS_STOP_RE = re.compile(
    r"(?<!\w)(?:وهاتف|وهاتفي|هاتفي|هاتف(?=[ \t\u00a0]*[:\d])"
    r"|وبريد|وبريدي|بريدي|بريد(?=[ \t\u00a0]*[:@]|[ \t\u00a0]+[إا]لكتروني)"
    r"|ورقم|ورقمي|رقمي|والرقم|والبريد|والهاتف"
    r"|وإيميلي|وايميلي|وعنواني|وعنوانه|عنواني|عنوانه|والعنوان"
    r"|واسمي|اسمي|إسمي|وتليفوني|تليفوني)(?!\w)"
)
_ADDRESS_KW_RE = re.compile(
    r"(?<!\w)"
    r"(?:(?P<num>\d{1,5}(?:[ \t\u00a0]?[أإآابجدهزحطA-Za-z]"
    rf"(?![{_AR_LETTER}A-Za-z])|/\d{{1,4}})?)[ \t\u00a0]+)?"
    r"(?P<kw>شارع|ش\.|ش|طريق|ميدان|ح[يى]|قرية|قريه|عمارة|عماره|برج|المنطقة|المنطقه)"
    rf"(?:[ \t\u00a0]*\r?\n[ \t\u00a0]*|[ \t\u00a0]+"
    rf"|(?<=ش\.)(?!(?:م|ذ)\.(?:[^\w]|$|[{_AR_LETTER}])))"
)
_ABBR_DOT_RE = re.compile(rf"(?<![{_AR_LETTER}A-Za-z])(?:د|م|أ|Dr|Mr|Ms|St)\.$")

_GENERIC_ADDRESS_HEADS: dict[str, frozenset[str]] = {
    "شارع": frozenset(
        {
            "تجاري",
            "رئيسي",
            "عام",
            "فرعي",
            "جانبي",
            "مظلم",
            "واحد",
            "اخر",
            "تاني",
            "ثاني",
        }
    ),
    "ش": frozenset(
        {
            "تجاري",
            "رئيسي",
            "عام",
            "فرعي",
            "جانبي",
            "مظلم",
            "واحد",
            "اخر",
            "تاني",
            "ثاني",
        }
    ),
    "ش.": frozenset(
        {
            "تجاري",
            "رئيسي",
            "عام",
            "فرعي",
            "جانبي",
            "مظلم",
            "واحد",
            "اخر",
            "تاني",
            "ثاني",
        }
    ),
    "حي": frozenset(
        {
            "تاني",
            "ثاني",
            "اخر",
            "جديد",
            "قديم",
            "تجاري",
            "سكني",
            "شعبي",
            "راقي",
            "واحد",
        }
    ),
    "برج": frozenset(
        {
            "المراقبه",
            "مراقبه",
            "الكهرباء",
            "كهرباء",
            "الاشاره",
            "اشاره",
            "الاتصالات",
            "اتصالات",
            "التحكم",
            "تحكم",
            "التبريد",
            "تبريد",
            "الارسال",
            "ارسال",
            "المياه",
            "مياه",
            "الحراسه",
            "حراسه",
        }
    ),
    "طريق": frozenset(
        {
            "عام",
            "سريع",
            "قانوني",
            "صحيح",
            "غير",
            "اخر",
            "واحد",
            "مباشر",
            "الخطا",
            "العمل",
            "التعويض",
            "التفاوض",
            "التقاضي",
            "الطعن",
            "التسويه",
            "التحكيم",
            "التاديب",
            "القانون",
        }
    ),
    "المنطقه": frozenset(
        {
            "الحره",
            "الاقتصاديه",
            "الصناعيه",
            "الحدوديه",
            "الجمركيه",
            "المحدده",
            "المخصصه",
            "الجغرافيه",
        }
    ),
}

_ADDRESS_CONT_QUALIFIERS: frozenset[str] = frozenset(
    {
        "الدور",
        "دور",
        "شقه",
        "عماره",
        "مبني",
        "قطعه",
        "بلوك",
        "وحده",
        "مكتب",
        "محل",
        "مصنع",
        "فيلا",
        "برج",
        "مركز",
        "مدينه",
        "قريه",
        "حي",
        "قسم",
        "منطقه",
        "محافظه",
        "شارع",
        "ش",
        "ميدان",
        "كورنيش",
        "طريق",
        "ناصيه",
        "حدائق",
        "كفر",
        "ميت",
        "ابو",
        "منشاه",
        "بولاق",
        "زهراء",
        "جنب",
        "بجنب",
        "امام",
        "بجوار",
        "خلف",
        "قرب",
        "مقابل",
        "تقاطع",
        "رقم",
        "الحي",
        "عزبه",
        "العزبه",
        "مساكن",
        "المساكن",
        "كومباوند",
        "كمبوند",
        "التجمع",
        "تجمع",
        "الشقه",
        "العماره",
        "البرج",
        "المنطقه",
        "المدينه",
        "القريه",
        "الشارع",
        "المركز",
        "القسم",
        "المحافظه",
        "مجاوره",
        "المجاوره",
        "القطاع",
        "قطاع",
        "المرحله",
        "مرحله",
        "القطعه",
        "البلوك",
        "العقار",
        "عقار",
    }
)
_FACILITY_QUALIFIERS: frozenset[str] = frozenset({"مكتب", "قسم", "المكتب", "القسم"})
_ADDR_COMPLAINT_VERB_RE = re.compile(
    r"(?<!\w)و?(?:رفض|رفضت|يرفض|ترفض|يعمل|تعمل|بيعمل|بتعمل|عايز|عايزه"
    r"|محتاج|محتاجه|مقفل|مقفول|قفل|مش|قدم|قدمت|بتاعتي|بتاعي|بتاع"
    r"|قالي|قال|قالت|قالتلي|ارجع|مفيش)(?!\w)"
)
_AR_ORDINALS: frozenset[str] = frozenset(
    {
        "الاولي",
        "الاول",
        "الثانيه",
        "الثاني",
        "التانيه",
        "التاني",
        "الثالثه",
        "الثالث",
        "التالته",
        "التالت",
        "الرابعه",
        "الرابع",
        "الخامسه",
        "الخامس",
        "السادسه",
        "السادس",
        "السابعه",
        "السابع",
        "الثامنه",
        "الثامن",
        "التامنه",
        "التامن",
        "التاسعه",
        "التاسع",
        "العاشره",
        "العاشر",
        "الحاديه",
    }
)
_NON_ADDR_BRIDGE_STARTS: frozenset[str] = frozenset(
    {
        "هل",
        "عايز",
        "عايزه",
        "محتاج",
        "محتاجه",
        "انا",
        "وانا",
        "اللي",
        "مش",
        "لا",
        "لم",
        "لن",
        "لكن",
        "ولكن",
        "بس",
        "عشان",
    }
)

_EGYPT_PLACES: frozenset[str] = frozenset(
    {
        "القاهره",
        "الجيزه",
        "الاسكندريه",
        "الاسكندرية",
        "القليوبيه",
        "الغربيه",
        "الدقهليه",
        "الشرقيه",
        "المنوفيه",
        "البحيره",
        "كفر الشيخ",
        "دمياط",
        "بورسعيد",
        "الاسماعيليه",
        "السويس",
        "الفيوم",
        "بني سويف",
        "المنيا",
        "اسيوط",
        "سوهاج",
        "قنا",
        "الاقصر",
        "اسوان",
        "البحر الاحمر",
        "مطروح",
        "الوادي الجديد",
        "شمال سيناء",
        "جنوب سيناء",
        "المعادي",
        "المعادي الجديده",
        "الزمالك",
        "الدقي",
        "المهندسين",
        "مصر الجديده",
        "مدينه نصر",
        "حلوان",
        "شبرا",
        "الهرم",
        "فيصل",
        "امبابه",
        "العجوزه",
        "العباسيه",
        "جاردن سيتي",
        "وسط البلد",
        "التجمع",
        "التجمع الاول",
        "التجمع الثالث",
        "التجمع الخامس",
        "القاهره الجديده",
        "الشيخ زايد",
        "اكتوبر",
        "6 اكتوبر",
        "السادس من اكتوبر",
        "العاشر من رمضان",
        "الشروق",
        "العبور",
        "بدر",
        "الرحاب",
        "مدينتي",
        "حدائق القبه",
        "المقطم",
        "القطاميه",
        "زهراء المعادي",
        "بولاق",
        "بولاق الدكرور",
        "الزاويه الحمراء",
        "روض الفرج",
        "حدائق الاهرام",
        "شبرا الخيمه",
        "ميت غمر",
        "كفر الدوار",
        "ابو كبير",
        "بلبيس",
        "عين شمس",
        "المطريه",
        "المرج",
        "دار السلام",
        "البساتين",
        "السيده زينب",
        "مصر القديمه",
        "طنطا",
        "المحله",
        "المحله الكبري",
        "المنصوره",
        "الزقازيق",
        "بنها",
        "شبين الكوم",
        "دمنهور",
        "الغردقه",
        "شرم الشيخ",
        "سموحه",
        "جليم",
        "ميامي",
        "سيدي جابر",
        "ستانلي",
        "لوران",
        "المنتزه",
        "العجمي",
        "سيدي بشر",
    }
)
_FOLDED_EGYPT_PLACES: frozenset[str] = frozenset(_fold_word(p) for p in _EGYPT_PLACES)
_SORTED_EGYPT_PLACES: tuple[str, ...] = tuple(
    sorted(_FOLDED_EGYPT_PLACES, key=len, reverse=True)
)
_CONT_SEP_RE = re.compile(r"(?:[،,][ \t\u00a0]*|\r?\n[ \t\u00a0]*)")
_WORD_TOKEN = rf"(?:[A-Za-z]{{2,}}|(?:[{_AR_LETTER}]{_AR_MARK_RUN}){{2,}})"
_NAME_CAPTURE = rf"(?P<name>{_WORD_TOKEN}(?:[ \t\u00a0]+{_WORD_TOKEN}){{0,4}})"
_WAW_CHAIN_RE = re.compile(rf"[ \t\u00a0]+و{_NAME_CAPTURE}")
_SEP = (
    r"(?:[ \t\u00a0]*/[ \t\u00a0]*(?:\r?\n[ \t\u00a0]*)?"
    r"|[ \t\u00a0]*:[ \t\u00a0]*(?:\r?\n[ \t\u00a0]*)?"
    r"|[ \t\u00a0]*\r?\n[ \t\u00a0]*"
    r"|[ \t\u00a0]+)"
)

_HONORIFIC_PERSON_RE = re.compile(
    r"(?<!\w)[وف]?"
    r"(?:السيدة|السيده|السيد|الأستاذة|الأستاذه|الأستاذ|الاستاذة|الاستاذه|الاستاذ"
    r"|الحاجة|الحاجه|الحاج|الدكتورة|الدكتوره|الدكتور|المهندسة|المهندسه|المهندس"
    r"|(?<!\.)(?:أ\.|م\.)|(?<!\.)د\.|(?<=أ\.)د\.|Mr\.?|Mrs\.?|Ms\.?|Dr\.?)"
    rf"{_SEP}(?={_NAME_CAPTURE})"
)
# Distinguish "الحاجة" (Hajja) from the legal idiom "دعت/دون الحاجة إلى/لذلك".
_HAJJA_PRE_RE = re.compile(r"(?:دعت|دون|لعدم)[ \t\u00a0]+$")
_HAJJA_POST_RE = re.compile(
    r"^(?:إلى|الى|لذلك|له|لها|لهم|لوجود|لاستمرار|لتمديد|لتحديد|لتقديم"
    r"|لإصلاح|لاصلاح|لمراجعة|لتعديل|لتنفيذ|لتوقيع|يمكن)(?!\w)"
)

_ROLE_PERSON_RE = re.compile(
    r"(?<!\w)[وفل]?(?:"
    r"(?:اسم[ \t\u00a0]+الموكل|الموكلة|الموكله|الموكل"
    r"|المدعى[ \t\u00a0]+عليه|المدعي[ \t\u00a0]+عليه"
    r"|المدعى[ \t\u00a0]+عليها|المدعي[ \t\u00a0]+عليها"
    r"|المدعي[ \t\u00a0]+بالحق[ \t\u00a0]+المدني|المدعية|المدعيه|المدعي"
    r"|المتهمة|المتهمه|المتهم|الشاهدة|الشاهده|الشاهد"
    r"|(?:المحامي|الوكيل|المدير)[ \t\u00a0]+"
    r"(?:القديم|السابق|الحالي)[ \t\u00a0]+كان)"
    rf"{_SEP}"
    r"|(?:المحامية|المحاميه|المحامي)"
    r"(?:[ \t\u00a0]*/[ \t\u00a0]*(?:\r?\n[ \t\u00a0]*)?"
    r"|[ \t\u00a0]*:[ \t\u00a0]*(?:\r?\n[ \t\u00a0]*)?))"
    rf"(?={_NAME_CAPTURE})"
)
_BARE_LAWYER_PERSON_RE = re.compile(
    rf"(?<!\w)[وفل]?(?:المحامية|المحاميه|المحامي)[ \t\u00a0]+(?={_NAME_CAPTURE})"
)

# Generic nouns "العامل/الموظف" appear in almost every labour-law article, so
# require a case-narrative cue before them to avoid masking statutory prose.
_WORKER_ROLE_PERSON_RE = re.compile(
    r"(?<!\w)[وف]?"
    r"(?:أصيب|اصيب|أصيبت|اصيبت|حضر|حضرت|قدم|قدمت|طعن|طعنت|وقع|وقعت"
    r"|أقر|اقر|أقرت|اقرت|أفاد|افاد|أفادت|افادت|أبلغ|ابلغ|أبلغت|ابلغت"
    r"|اشتكى|اشتكت|ادعى|ادعت|استقال|استقالت|أحيل|احيل|أحيلت|احيلت|اسم)"
    r"[ \t\u00a0]+"
    r"(?:العاملة|العامله|العامل|الموظفة|الموظفه|الموظف)"
    rf"{_SEP}(?={_NAME_CAPTURE})"
)

# Self-introductions and relation/party triggers (SCRUM-481).
_SELF_INTRO_ANA_RE = re.compile(rf"(?<!\w)[وف]?[أا]نا[ \t\u00a0]+(?={_NAME_CAPTURE})")
_EXPLICIT_SELF_INTRO_RE = re.compile(
    r"(?<!\w)"
    r"(?:[وف]?ب?[أاإ]سم[يى](?:[ \t\u00a0]+هو)?|(?i:my[ \t]+name(?:[ \t]+is|['’]s)))"
    rf"{_SEP}(?={_NAME_CAPTURE})"
)
_STRICT_KNOWN_FIRST_RE = re.compile(
    rf"(?<!\w)[وف]?(?:معاك|رئيس[يى]|اسمه|اسمها){_SEP}(?={_NAME_CAPTURE})"
)
_RELATION_PERSON_RE = re.compile(
    r"(?<!\w)[وف]?(?:أخت[يى]|اخت[يى]|أخ[يى]|اخ[يى]|اخويا|زوج[يى]|زوجت[يى]"
    r"|والد[يى]|والدت[يى]|مدير[يى])"
    rf"{_SEP}(?={_NAME_CAPTURE})"
)
_PREPOSITION_PERSON_RE = re.compile(
    rf"(?<!\w)[وف]?(?:باسم|ضد)[ \t\u00a0]+(?={_NAME_CAPTURE})"
)

_KNOWN_AR_FIRST_NAMES: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "احمد",
        "محمود",
        "محمد",
        "مصطفي",
        "يوسف",
        "كريم",
        "عادل",
        "سامح",
        "ايهاب",
        "حسني",
        "خليفه",
        "مؤمن",
        "مومن",
        "فؤاد",
        "لؤي",
        "رؤوف",
        "رووف",
        "ياسين",
        "زكي",
        "صبري",
        "بيشوي",
        "كيرلس",
        "ابانوب",
        "بيتر",
        "ماركو",
        "جورج",
        "ميشيل",
        "توني",
        "مايكل",
        "رمسيس",
        "بولس",
        "مكرم",
        "بطرس",
        "خديجه",
        "حفصه",
        "جني",
        "بيومي",
        "متولي",
        "شحاته",
        "كرم",
        "حنفي",
        "راشد",
        "غالي",
        "شاذلي",
        "مالك",
        "هيلين",
        "سعديه",
        "عطا",
        "حمدان",
        "عيسي",
        "صابرين",
        "ميرنا",
        "مارينا",
        "دميانه",
        "فيفيان",
        "رائد",
        "رايد",
        "فائز",
        "عايش",
        "عايشه",
        "نيفين",
        "شنوده",
        "زغلول",
        "عبدو",
        "فاليري",
        "بالي",
        "مسلم",
        "مؤنس",
        "يس",
        "نصر",
        "سرحان",
        "دسوقي",
        "شناوي",
        "سلامه",
        "بكري",
        "بدوي",
        "مهدي",
        "مرسي",
        "بركات",
        "عوض",
        "رزق",
        "حلمي",
        "فهمي",
        "بسيوني",
        "محجوب",
        "مهران",
        "عمرو",
        "خالد",
        "طارق",
        "ياسر",
        "حسام",
        "فريد",
        "حازم",
        "جمال",
        "وليد",
        "سيد",
        "اسلام",
        "ساره",
        "هاله",
        "مني",
        "رانيا",
        "سلوي",
        "ايمان",
        "ناديه",
        "شيماء",
        "فاطمه",
        "علي",
        "حسن",
        "حسين",
        "ابراهيم",
        "اسماعيل",
        "عمر",
        "سعيد",
        "شريف",
        "هشام",
        "تامر",
        "ايمن",
        "اشرف",
        "علاء",
        "عماد",
        "عصام",
        "رامي",
        "شادي",
        "هاني",
        "مينا",
        "جرجس",
        "ماجد",
        "مجدي",
        "نبيل",
        "سامي",
        "سمير",
        "عاطف",
        "صلاح",
        "ناصر",
        "منصور",
        "فتحي",
        "فوزي",
        "رشدي",
        "شوقي",
        "سليمان",
        "رمضان",
        "شعبان",
        "رجب",
        "محسن",
        "مدحت",
        "ممدوح",
        "معتز",
        "مروان",
        "مازن",
        "ادهم",
        "اكرم",
        "امير",
        "انس",
        "باسم",
        "باسل",
        "بلال",
        "بهاء",
        "توفيق",
        "ثروت",
        "جابر",
        "جلال",
        "حاتم",
        "حامد",
        "حمدي",
        "حمزه",
        "داود",
        "رافت",
        "راغب",
        "رامز",
        "ربيع",
        "رضا",
        "رفعت",
        "زكريا",
        "زياد",
        "سالم",
        "سعد",
        "سليم",
        "سيف",
        "شاكر",
        "شهاب",
        "صابر",
        "صادق",
        "صالح",
        "صبحي",
        "صفوت",
        "ضاحي",
        "ضياء",
        "طلعت",
        "طه",
        "ظافر",
        "عامر",
        "عباس",
        "عبد",
        "عثمان",
        "عدلي",
        "عزت",
        "عزمي",
        "عطيه",
        "عفيفي",
        "فادي",
        "فارس",
        "فاروق",
        "فاضل",
        "فايز",
        "فخري",
        "فرج",
        "فواد",
        "فيصل",
        "قاسم",
        "كامل",
        "كمال",
        "لطفي",
        "لوي",
        "ماهر",
        "مبارك",
        "مختار",
        "مراد",
        "مسعد",
        "مشاري",
        "منير",
        "مهند",
        "موسي",
        "نادر",
        "ناجي",
        "نبيه",
        "نجيب",
        "نزار",
        "نور",
        "هادي",
        "هاشم",
        "هيثم",
        "وائل",
        "وجدي",
        "وجيه",
        "وحيد",
        "وسام",
        "وسيم",
        "وهبه",
        "وهبي",
        "يحيي",
        "يسري",
        "يعقوب",
        "يونس",
        "ابو",
        "ام",
        "امين",
        "راضي",
        "جميل",
        "لطيف",
        "حكيم",
        "عزيز",
        "ناجح",
        "اميره",
        "امنيه",
        "امل",
        "اماني",
        "انتصار",
        "انجي",
        "اسماء",
        "اسراء",
        "الاء",
        "ايه",
        "ابتسام",
        "ايناس",
        "بسمه",
        "بسنت",
        "تغريد",
        "تهاني",
        "ثناء",
        "جهاد",
        "جيهان",
        "حبيبه",
        "حسناء",
        "حنان",
        "خلود",
        "داليا",
        "دعاء",
        "دينا",
        "رحاب",
        "رحمه",
        "رشا",
        "رضوي",
        "رغده",
        "رفيده",
        "رقيه",
        "رنا",
        "روان",
        "ريم",
        "ريهام",
        "زينب",
        "سالي",
        "ساميه",
        "سحر",
        "سعاد",
        "سلمي",
        "سماح",
        "سمر",
        "سميره",
        "سميه",
        "سناء",
        "سندس",
        "سها",
        "سهام",
        "سهير",
        "سوزان",
        "شاهنده",
        "شروق",
        "شيرين",
        "صفاء",
        "صفيه",
        "ضحي",
        "عائشه",
        "عبير",
        "عزه",
        "عفاف",
        "علا",
        "علياء",
        "غاده",
        "فاتن",
        "فاديه",
        "فرح",
        "فريده",
        "كريمه",
        "كوثر",
        "لامياء",
        "لبني",
        "لمياء",
        "ليلي",
        "ماجده",
        "ماري",
        "ماريان",
        "مايسه",
        "مروه",
        "مريم",
        "مشيره",
        "ملك",
        "منار",
        "منال",
        "منه",
        "مها",
        "مهجه",
        "ميار",
        "مياده",
        "مي",
        "ميرفت",
        "نادين",
        "ناهد",
        "نجلاء",
        "نجوي",
        "ندي",
        "نرمين",
        "نسمه",
        "نسرين",
        "نشوي",
        "نعمه",
        "نهال",
        "نهله",
        "نهي",
        "نورا",
        "نوران",
        "نورهان",
        "نيره",
        "هاجر",
        "هبه",
        "هدي",
        "هدير",
        "هناء",
        "هند",
        "هويدا",
        "وفاء",
        "ولاء",
        "يارا",
        "ياسمين",
        "يسرا",
        "يمني",
    }
)
_ADJECTIVE_AMBIGUOUS_FIRST_NAMES: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "سعيد",
        "كريم",
        "عادل",
        "شريف",
        "صالح",
        "امين",
        "محسن",
        "راضي",
        "صابر",
        "جميل",
        "لطيف",
        "نبيل",
        "ماهر",
        "نادر",
        "حكيم",
        "فريد",
        "وحيد",
        "امل",
        "نور",
        "رحمه",
        "نعمه",
        "حنان",
        "سليم",
        "عزيز",
        "سامي",
        "ناجح",
        "راغب",
        "عبد",
        "مالك",
        "ام",
        "علي",
        "رفعت",
        "طلعت",
        "صادق",
        "سالم",
        "فرح",
        "نصر",
        "فضل",
        "عوض",
        "خلف",
        "جبر",
        "فرج",
        "رزق",
        "طالب",
    }
)
_AL_SURNAMES: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "السيد",
        "الشريف",
        "الشناوي",
        "الدسوقي",
        "المصري",
        "العربي",
        "الجندي",
        "البدري",
        "النجار",
        "الحداد",
        "الخولي",
        "الشافعي",
        "الصاوي",
        "العطار",
        "الغندور",
        "الفقي",
        "الكيلاني",
        "المغربي",
        "المنشاوي",
        "الوكيل",
        "البنا",
        "الحسيني",
        "الرفاعي",
        "السعدني",
        "السعيد",
        "الشرقاوي",
        "الطوخي",
        "العوضي",
        "المليجي",
    }
)
_LIVING_PREPS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {"في", "مع", "عند", "هنا", "هناك", "برا", "بره", "لوحده", "لوحدها"}
)
_ENGLISH_JOB_TITLE_WORDS: frozenset[str] = frozenset(
    {
        "fullstack",
        "frontend",
        "backend",
        "full",
        "stack",
        "software",
        "engineer",
        "sales",
        "manager",
        "developer",
        "designer",
        "analyst",
        "accountant",
        "director",
        "officer",
        "specialist",
        "coordinator",
        "consultant",
        "architect",
        "lead",
        "senior",
        "junior",
        "chief",
        "executive",
        "assistant",
        "associate",
        "intern",
        "marketing",
        "product",
        "project",
        "business",
        "operations",
        "finance",
        "legal",
        "medical",
        "customer",
        "support",
        "service",
        "technical",
        "data",
        "quality",
        "human",
        "resources",
        "teacher",
        "doctor",
        "lawyer",
        "driver",
        "technician",
        "supervisor",
        "administrator",
        "team",
        "head",
        "staff",
        "general",
        "regional",
        "branch",
        "office",
        "web",
        "mobile",
        "cloud",
        "network",
        "system",
        "systems",
        "security",
        "devops",
        "graphic",
        "content",
        "digital",
        "account",
        "client",
        "supply",
        "chain",
        "logistics",
        "warehouse",
        "production",
        "maintenance",
        "civil",
        "mechanical",
        "electrical",
        "nurse",
        "pharmacist",
        "chef",
        "cashier",
        "receptionist",
        "agent",
        "freelancer",
        "founder",
        "owner",
        "student",
        "graduate",
    }
)
_WAW_NAME_WORDS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "وليد",
        "وائل",
        "وسام",
        "وفاء",
        "وحيد",
        "وجدي",
        "وجيه",
        "وداد",
        "ورده",
        "وسيم",
        "وهبه",
        "وهيب",
        "وهبي",
        "وصفي",
        "واصل",
        "وافي",
        "وعد",
        "ولاء",
        "ونيس",
        "وديع",
        "وهيبه",
        "وجدان",
        "ورود",
        "وسيله",
        "وصال",
        "وضاح",
        "وليم",
        "ويصا",
        "واصف",
        "وقار",
        "وفيه",
        "وفيق",
        "وفقي",
        "وهدان",
        "وسن",
        "وتين",
        "وريف",
        "وشاح",
        "والي",
        "ورداني",
        "وقاد",
        "وفا",
    }
)
_COLLOQUIAL_NON_NAME_WORDS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "اللي",
        "الي",
        "حق",
        "ده",
        "دي",
        "دول",
        "بتاع",
        "بتاعي",
        "بتاعتي",
        "بتاعه",
        "بتاعها",
        "بتاعتها",
        "بتاعنا",
        "بتاعتنا",
        "بتاعهم",
        "بتاعتهم",
        "بتاعك",
        "بتاعتك",
        "بتوع",
        "بتوعي",
        "بتوعه",
        "بتوعها",
        "بتوعنا",
        "موجود",
        "موجوده",
        "مكتوب",
        "مكتوبه",
        "مسجل",
        "مسجله",
        "مذكور",
        "مذكوره",
        "مطبوع",
        "ناقص",
        "مختلف",
        "لسه",
        "مسيحي",
        "مسلم",
        "جدا",
        "طرد",
        "فصل",
        "خصم",
        "سافر",
        "طلقني",
        "نقلني",
        "طلقتني",
        "نقلها",
        "نقلهم",
        "حضروا",
        "رفضوا",
        "وقعوا",
        "شهدوا",
        "غابوا",
        "تغيبوا",
        "اتفقوا",
        "مات",
        "راح",
        "جه",
        "عمل",
        "باع",
        "اشتري",
        "ضرب",
        "شتم",
        "هدد",
        "رفض",
        "وقف",
        "غير",
        "حول",
        "عنده",
        "عندها",
        "عندهم",
        "عندي",
        "عندك",
        "ساب",
        "سابت",
        "سابني",
        "خدت",
        "خد",
        "اخد",
        "اخدت",
        "فتح",
        "فتحت",
        "تعبان",
        "تعبانه",
        "مريض",
        "مريضه",
        "بيخصم",
        "بيضايقني",
        "بيضرب",
        "بيضربني",
        "بيشتم",
        "بيشتمني",
        "بيهدد",
        "بيهددني",
        "بيرفض",
        "بيطلب",
        "بيعمل",
        "بيعملي",
        "بيقول",
        "بيقولي",
        "بيشتغل",
        "بيسافر",
        "بيصرف",
        "بيطرد",
        "بيطردني",
        "بتشتغل",
        "بتقول",
        "بنشتغل",
        "هيموت",
        "هيسافر",
        "هيعمل",
        "هيفصل",
        "هيفصلني",
        "طردني",
        "ضربني",
        "فصلني",
        "شتمني",
        "هددني",
        "بعتلي",
        "قالي",
        "ماجرلي",
        "قالتلي",
        "عايز",
        "عايزه",
        "مش",
        "محتاج",
        "محتاجه",
    }
)
_AMBIG_ROLE_NEXT_NON_NAMES: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "التصالح",
        "التنازل",
        "التسويه",
        "في",
        "عليه",
        "عليها",
        "له",
        "لها",
        "محكمه",
        "بالبراءه",
        "بالادانه",
        "بالغرامه",
        "بالحبس",
        "الجنسيه",
        "مقيم",
        "مقيمه",
        "الجنسي",
        "قضائي",
        "نهائي",
        "غيابي",
        "حضوري",
        "براءه",
        "ادانه",
    }
)


_AR_VERB_CLAUSE_WORDS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "قالي",
        "قاله",
        "قالها",
        "قالتلي",
        "قال",
        "قالت",
        "كتب",
        "كتبت",
        "اتكتب",
        "اتفصل",
        "اتطرد",
        "اتخصم",
        "اتعمل",
        "اتلغي",
        "اتمنع",
        "ضربه",
        "ضربها",
        "ضربني",
        "رفض",
        "رفضت",
        "رفضني",
        "طرد",
        "طردني",
        "خصم",
        "خصملي",
        "فصل",
        "فصلني",
        "شتم",
        "هدد",
        "باع",
        "اشتري",
        "سافر",
        "قدم",
        "قدمت",
        "عمل",
        "عملت",
        "استقال",
        "استقالت",
        "اثبت",
        "ازاي",
        "ارفع",
        "عايز",
        "عايزه",
        "محتاج",
        "محتاجه",
        "غلط",
        "صح",
        "ممكن",
        "لازم",
        "بيخصم",
        "بيعمل",
        "بيقول",
        "بيشتغل",
        "بيطرد",
        "بيضرب",
        "طلقني",
        "نقلني",
        "طلقتني",
        "نقلها",
        "نقلهم",
        "حضروا",
        "رفضوا",
        "وقعوا",
        "شهدوا",
        "غابوا",
        "تغيبوا",
        "اتفقوا",
        "مات",
        "مريض",
        "تعبان",
        "مضي",
        "مضيت",
        "وقع",
        "وقعت",
        "سرق",
        "نصب",
        "اخد",
        "خد",
        "خدت",
        "ساب",
        "سابني",
        "مسك",
        "كسر",
        "حرق",
        "حبس",
        "بلغ",
        "بلغت",
        "طلبت",
        "دفع",
        "دفعت",
        "سدد",
        "استلم",
        "استلمت",
        "منع",
        "منعني",
        "وقف",
        "وقفني",
        "لغي",
        "حول",
        "حولني",
        "نقل",
        "نقلني",
        "بعت",
        "بعتلي",
        "راح",
        "راحت",
        "جه",
        "جت",
        "شال",
        "سابه",
        "قفل",
        "اتصل",
        "رد",
        "ردت",
        "بدا",
        "بدات",
        "خلص",
        "خلصت",
        "نسي",
        "افتكر",
        "قعد",
        "طلع",
        "نزل",
        "مشي",
    }
)


_PREP_NON_NAME_WORDS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "مستعار",
        "مدينه",
        "اصابات",
        "رب",
        "اخويا",
        "اختي",
        "نفسه",
        "نفسها",
        "الغير",
        "قانون",
        "مصلحه",
        "حساب",
        "القانون",
        "الدوله",
        "الشركه",
    }
)
_WORKER_NON_NAME_WORDS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "استقالته",
        "استقالتها",
        "استقاله",
        "شكوي",
        "شكوته",
        "طعنه",
        "دعواه",
        "طلبه",
        "تظلمه",
        "اقراره",
        "مذكرته",
        "محضره",
        "استمارته",
        "استماره",
        "رخصته",
        "بطاقته",
        "صوره",
        "نسخه",
        "بيان",
        "تقرير",
        "افاده",
        "بلاغ",
        "بلاغه",
    }
)
_ROLE_BLOCKED_PREFIX_WORDS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "بالحبس",
        "بالغرامه",
        "بالبراءه",
        "بالادانه",
        "بالفصل",
        "بالانذار",
        "بالسجن",
        "بالقانون",
        "بالحكم",
        "بالحق",
        "بالعقد",
        "بالشركه",
        "بالعمل",
        "بالاجر",
        "بالخصم",
        "بالخارج",
        "للمحكمه",
        "للعمل",
        "للشركه",
        "للتحقيق",
        "للمحاكمه",
        "للقانون",
        "للنيابه",
        "للفصل",
        "للقاضي",
        "للمدعي",
        "كالمتهم",
        "كالشاهد",
        "فالحكم",
        "والحكم",
        "والمدعي",
        "والمتهم",
    }
)
_AMBIG_ANA_DESC_WORDS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "عقار",
        "طفلين",
        "اطفال",
        "عزباء",
        "مطلق",
        "مطلقه",
        "ارمل",
        "ارمله",
        "واحد",
        "وحيد",
    }
)


def _is_arabic_verb_or_clause_word(word: str, *, allow_prefix: bool = False) -> bool:
    folded = _fold_word(word)
    if folded in _KNOWN_AR_FIRST_NAMES:
        return False
    if folded in _AR_VERB_CLAUSE_WORDS:
        return True
    if allow_prefix and folded.startswith(("ات", "بي", "ماجر")):
        return True
    return False


def _is_colloquial_non_name(word: str) -> bool:
    folded = _fold_word(word)
    if folded in _KNOWN_AR_FIRST_NAMES:
        return False
    if folded in _COLLOQUIAL_NON_NAME_WORDS or _is_arabic_verb_or_clause_word(
        word, allow_prefix=True
    ):
        return True
    if folded.startswith(("ات", "ماجر", "ال")):
        return True
    return False


_OFFICIAL_TITLE_WORDS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "السيد",
        "السيدة",
        "السيده",
        "الأستاذ",
        "الاستاذ",
        "الأستاذة",
        "الاستاذة",
        "الحاج",
        "الحاجة",
        "الدكتورة",
        "المهندسة",
        "سعادة",
        "معالي",
        "فضيلة",
        "سيادة",
        "حضرة",
        "mr",
        "mrs",
        "ms",
        "dr",
        "الوزير",
        "الوزيرة",
        "الرئيس",
        "الرئيسة",
        "المستشار",
        "المستشارة",
        "القاضي",
        "القاضية",
        "المحافظ",
        "النائب",
        "النائبة",
        "المدير",
        "المديرة",
        "المختص",
        "المختصة",
        "العام",
        "العامة",
        "الأمين",
        "الوكيل",
        "الوكيلة",
        "المفتش",
        "المفتشة",
        "النيابة",
        "الشرطة",
        "الشركة",
        "القانون",
        "الأول",
        "الأولى",
        "الثاني",
        "الثالث",
        "الرابع",
        "الخامس",
        "الحالي",
        "السابق",
        "القديم",
        "الجديد",
        "الوحيد",
        "المتهم",
        "المتهمة",
        "المدعي",
        "المدعية",
        "الموكل",
        "الموكلة",
        "الشاهد",
        "الشاهدة",
        "المحامي",
        "المحامية",
        "الطبيب",
        "المهندس",
        "الدكتور",
        "الخبير",
        "الموظف",
        "الموظفة",
        "العامل",
        "العاملة",
        "الخصم",
        "البنك",
        "المالك",
        "المستأجر",
        "المؤجر",
        "الزوج",
        "الزوجة",
        "الأب",
        "الأم",
        "الإداري",
        "العاملين",
        "المسؤول",
        "المسئول",
        "الكريم",
        "الفاضل",
        "المحترم",
    }
)

# Preposition targets that indicate raw "على" is the preposition "on",
# not the Egyptian given name "علي".
_PREP_AFTER_ALA: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "أن",
        "إن",
        "ما",
        "كل",
        "بعض",
        "غير",
        "هذا",
        "هذه",
        "ذلك",
        "تلك",
        "سبيل",
        "أساس",
        "حساب",
        "موقع",
        "رقم",
        "هاتف",
        "بريد",
        "عنوان",
        "أجر",
        "موعد",
        "نحو",
        "وجه",
        "مدى",
        "عكس",
        "رغم",
        "إثر",
        "غرار",
        "ذات",
        "نفس",
        "يد",
        "عاتق",
        "نفقة",
        "فيسبوك",
        "واتساب",
        "علم",
        "خلاف",
        "وشك",
        "درايه",
        "اتصال",
        "تواصل",
        "ذمه",
        "قيد",
        "راس",
        "اتم",
        "امل",
        "مكتب",
        "مكتبه",
        "باب",
        "طريق",
        "طريقه",
        "حسابه",
        "عاتقه",
        "نفقته",
        "ذمته",
        "راسه",
        "يده",
        "يدي",
        "مسؤوليه",
        "مسئوليه",
        "درجه",
        "مستوي",
        "استعداد",
        "اتفاق",
        "موعده",
        "وجوب",
        "خطا",
        "حق",
        "باطل",
        "صواب",
        "مضض",
        "فور",
        "فورا",
        "حد",
        "بينه",
        "بصيره",
        "ثقه",
        "يقين",
        "صله",
        "علاقه",
        "مدار",
        "مر",
        "طول",
        "مسافه",
        "بعد",
        "قرب",
        "راحته",
        "كفاله",
        "ضمان",
    }
)

# First tokens allowed directly before "الله" in Egyptian compound names.
_ALLAH_PREFIXES: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "عبد",
        "هبة",
        "منة",
        "سعد",
        "فرج",
        "رزق",
        "عوض",
        "عطا",
        "فتح",
        "نصر",
        "سيف",
        "نور",
        "فضل",
        "شكر",
        "خلف",
        "جبر",
        "أمة",
        "جار",
        "حمد",
        "نعمة",
    }
)

_NON_NAME_WORDS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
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
        "وعنواني",
        "وإيميلي",
        "وايميلي",
        "إيميلي",
        "ايميلي",
        "ورقمي",
        "ومديري",
        "في",
        "من",
        "إلى",
        "عن",
        "مع",
        "ضد",
        "أن",
        "إن",
        "الذي",
        "التي",
        "تقديم",
        "طلب",
        "يريد",
        "يعمل",
        "يسكن",
        "يقيم",
        "ساكن",
        "ساكنة",
        "عايش",
        "عايشة",
        "مقيم",
        "مقيمة",
        "شغال",
        "شغالة",
        "وشغال",
        "وشغالة",
        "بشتغل",
        "اشتغل",
        "اشتغلت",
        "واشتغلت",
        "شغلنا",
        "نزلني",
        "مريض",
        "مريضة",
        "بريء",
        "اتوفى",
        "توفي",
        "بيضايقني",
        "رافض",
        "مش",
        "عايز",
        "عايزة",
        "محتاج",
        "محتاجة",
        "تقدر",
        "يقدر",
        "عندي",
        "معايا",
        "رايح",
        "جاي",
        "هعمل",
        "اتفصلت",
        "اتطردت",
        "لديه",
        "حيث",
        "قد",
        "لم",
        "لا",
        "هل",
        "ما",
        "يجوز",
        "يمكن",
        "تسري",
        "تلتزم",
        "يلتزم",
        "تنص",
        "يجب",
        "يحق",
        "يعاقب",
        "يكون",
        "تكون",
        "عدم",
        "حالة",
        "بند",
        "يقدم",
        "رفع",
        "قدم",
        "قدمت",
        "وقدم",
        "وقدمت",
        "حضر",
        "حضرت",
        "وحضر",
        "وحضرت",
        "قال",
        "وقالت",
        "وقال",
        "ذكر",
        "وذكرت",
        "وذكر",
        "وطلب",
        "وطلبت",
        "ورفع",
        "ورفعت",
        "وطعن",
        "وطعنت",
        "ووقع",
        "ووقعت",
        "أعمل",
        "أسكن",
        "أقيم",
        "أرغب",
        "أريد",
        "أطلب",
        "أحتاج",
        "أشتغل",
        "أتعرض",
        "أعاني",
        "أحاول",
        "بشتكي",
        "بسأل",
        "متزوج",
        "متجوز",
        "أعزب",
        "مظلوم",
        "خريج",
        "مغترب",
        "مصرية",
        "يدعي",
        "أنكر",
        "اعترف",
        "اتصل",
        "اتصلت",
        "بي",
        "بنا",
        "به",
        "بها",
        "لي",
        "لنا",
        "له",
        "لها",
        "سيتواصل",
        "يتواصل",
        "تواصل",
        "معي",
        "معنا",
        "معه",
        "معها",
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
        "شركة",
        "مؤسسة",
        "هيئة",
        "بنك",
        "جهة",
        "وزارة",
        "محكمة",
        "نيابة",
        "مكتب",
        "نقابة",
        "جمعية",
        "دعوى",
        "قضية",
        "جنحة",
        "جناية",
        "هرب",
        "أحال",
        "رفض",
        "يطلب",
        "يطالب",
        "ادعى",
        "تقدم",
        "استأنف",
        "طعن",
        "تنازل",
        "تصالح",
        "سدد",
        "امتنع",
        "تخلف",
        "تغيب",
        "غاب",
        "يشهد",
        "حلف",
        "خالف",
        "ارتكب",
        "بالحق",
        "أثناء",
        "أرسل",
        "أرسلت",
        "وأرسل",
        "وأرسلت",
        "صاحب",
        "يقرر",
        "قررت",
        "وقررت",
        "موظف",
        "موظفة",
        "عامل",
        "عاملة",
        "المحامي",
        "المحامية",
        "المدعي",
        "المدعية",
        "الموكل",
        "الموكلة",
        "المتهم",
        "المتهمة",
        "الشاهد",
        "الشاهدة",
        "صورة",
        "قرار",
        "فصل",
        "خصم",
        "تعويض",
        "عيوب",
        "أحد",
        "أي",
        "بعض",
        "كل",
        "غير",
        "نفس",
        "نفسه",
        "نفسها",
        "مصلحة",
        "مصالح",
        "ومؤهله",
        "ومقدار",
        "بما",
        "للتحقيق",
        "للمحاكمة",
        "بالجهة",
        "قانون",
        "مبدأ",
        "الله",
        "التصالح",
        "التنازل",
        "التسويه",
        "اللي",
        "الي",
        "ده",
        "دي",
        "دول",
        "ولا",
        "لأ",
        "حق",
        "لسه",
        "بتاع",
        "بتاعي",
        "بتاعتي",
        "بتاعه",
        "بتاعها",
        "بتاعتها",
        "بتاعنا",
        "بتاعتنا",
        "بتاعهم",
        "بتاعتهم",
        "بتاعك",
        "بتاعتك",
        "بتوع",
        "بتوعي",
        "بتوعه",
        "بتوعها",
        "بتوعنا",
        "موجود",
        "موجوده",
        "مكتوب",
        "مكتوبه",
        "مسجل",
        "مسجله",
        "مذكور",
        "مذكوره",
        "مطبوع",
        "ناقص",
        "مختلف",
        "محاسب",
        "محاسبه",
        "مهندس",
        "مهندسه",
        "طبيب",
        "طبيبه",
        "دكتور",
        "دكتوره",
        "محامي",
        "محاميه",
        "مدرس",
        "مدرسه",
        "مبرمج",
        "مصمم",
        "سائق",
        "نجار",
        "سباك",
        "كهربائي",
        "فني",
        "مدير",
        "مديره",
        "سكرتير",
        "سكرتيره",
        "صيدلي",
        "صيدلانيه",
        "ممرض",
        "ممرضه",
        "طالبه",
        "تاجر",
        "بائع",
        "مقاول",
        "وكيل",
        "وكيله",
        "جدا",
        "مسيحي",
        "مسلم",
        "مطلقة",
        "يصدر",
        "تصدر",
        "اصدر",
        "أصدر",
        "قرارا",
        "بتحديد",
        "ينظم",
        "تنظم",
        "يحدد",
        "تحدد",
        "يلغي",
        "تلغي",
        "يعتمد",
        "تعتمد",
        "الجلسة",
        "الجلسه",
        "المصنع",
        "المحكمة",
        "المحكمه",
        "قبل",
        "بعد",
        "عند",
        "خلال",
        "شارع",
        "عمارة",
        "عماره",
        "برج",
        "طريق",
        "ميدان",
        "حي",
        "قرية",
        "قريه",
        "شقة",
        "شقه",
        "الدور",
        "دور",
        # Trigger words themselves must never be captured as names.
        "أنا",
        "اسمي",
        "معاك",
        "أختي",
        "أخي",
        "اخويا",
        "زوجي",
        "زوجتي",
        "والدي",
        "والدتي",
        "مديري",
        "رئيسي",
        "هو",
        "هي",
        "هم",
        "هذا",
        "هذه",
        "ذلك",
        "تلك",
        "كان",
        "كانت",
        # English stop / clause words
        "and",
        "or",
        "is",
        "are",
        "was",
        "were",
        "the",
        "my",
        "his",
        "her",
        "our",
        "their",
        "from",
        "with",
        "for",
        "to",
        "at",
        "in",
        "on",
        "of",
        "but",
        "who",
        "that",
        "this",
        "here",
        "refuses",
        "wants",
        "called",
        "has",
        "have",
        "not",
        "no",
        "never",
        "also",
        "still",
        "already",
        "written",
        "listed",
        "mentioned",
        "missing",
        "spelled",
        "wrong",
        "different",
        "registered",
        "signed",
        "printed",
        "shown",
        "included",
        "there",
        "up",
        "off",
        "out",
        "about",
        "under",
        "above",
        "below",
        "just",
        "only",
        "very",
        "really",
        "actually",
        "currently",
        "used",
        "being",
        "been",
        "be",
        "can",
        "will",
        "would",
        "should",
        "could",
        "may",
        "might",
        "must",
        "does",
        "do",
        "did",
        "isn",
        "wasn",
        "don",
    }
)


def _is_generic_address_head(keyword: str, body: str, *, has_leading_num: bool) -> bool:
    if has_leading_num:
        return False
    folded_kw = _fold_word(keyword)
    if folded_kw == "المنطقه":
        stripped = body.lstrip()
        if not stripped:
            return True
        if stripped[0].isdigit():
            return False
        toks = re.findall(rf"[{_AR_LETTER}A-Za-z]+", stripped)
        if not toks:
            return True
        first_f = _fold_word(toks[0])
        if first_f in _AR_ORDINALS or first_f in _FOLDED_EGYPT_PLACES:
            return False
        if (
            first_f in {"الصناعيه", "الحره", "الاقتصاديه"}
            and len(toks) >= 2
            and _fold_word(toks[1]) in _AR_ORDINALS
        ):
            return False
        if first_f in {"الصناعيه", "الحره", "الاقتصاديه"} and re.search(
            rf"^{re.escape(toks[0])}[ \t\u00a0]+\d", stripped
        ):
            return False
        if (
            len(toks) >= 2
            and f"{first_f} {_fold_word(toks[1])}" in _FOLDED_EGYPT_PLACES
        ):
            return False
        return True
    generic = _GENERIC_ADDRESS_HEADS.get(folded_kw)
    if not generic:
        return False
    first = re.match(rf"[{_AR_LETTER}A-Za-z\d]+", body.lstrip())
    if first is None:
        return True
    return _fold_word(first.group(0)) in generic


def _match_place_prefix_len(segment: str) -> int | None:
    """Return raw char length of the longest known Egypt place starting ``segment``
    at a word boundary (e.g. 'المعادي ومحتاج مساعدة' -> len('المعادي'))."""
    stripped = segment.lstrip()
    lead = len(segment) - len(stripped)
    if not stripped:
        return None
    # Build folded text paired with raw end index for each character.
    raw_ends: list[int] = []
    folded_chars: list[str] = []
    for i, ch in enumerate(stripped):
        if "\u064b" <= ch <= "\u065f" or ch in ("\u0670", "\u0640"):
            continue
        fch = ch.translate(_ARABIC_FOLD).casefold()
        if fch.isspace():
            if folded_chars and folded_chars[-1] != " ":
                folded_chars.append(" ")
                raw_ends.append(i + 1)
            elif folded_chars:
                raw_ends[-1] = i + 1
            continue
        folded_chars.append(fch)
        raw_ends.append(i + 1)
    folded = "".join(folded_chars)
    for place in _SORTED_EGYPT_PLACES:
        if folded.startswith(place):
            plen = len(place)
            if plen == len(folded) or folded[plen] == " ":
                return lead + raw_ends[plen - 1]
    return None


_UNIT_QUALIFIERS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "الدور",
        "دور",
        "شقة",
        "الشقة",
        "طابق",
        "الطابق",
        "وحدة",
        "الوحدة",
        "رقم",
        "قطعة",
        "القطعة",
        "بلوك",
        "البلوك",
        "مجاورة",
        "المجاورة",
        "قطاع",
        "القطاع",
        "مرحلة",
        "المرحلة",
        "عقار",
        "العقار",
        "الحي",
        "حي",
        "التجمع",
        "تجمع",
        "منطقة",
        "المنطقة",
    }
)
_ADDR_FLOOR_WORDS: frozenset[str] = _AR_ORDINALS | frozenset(
    _fold_word(w)
    for w in {
        "الارضي",
        "ارضي",
        "العلوي",
        "علوي",
        "الاخير",
        "اخير",
        "الميزانين",
        "ميزانين",
        "البدروم",
        "بدروم",
    }
)
_ADDR_NARRATIVE_WORDS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "ايجار",
        "الايجار",
        "مؤجر",
        "المؤجر",
        "مستاجر",
        "المستاجر",
        "مالك",
        "المالك",
        "قضيه",
        "القضيه",
        "دعوي",
        "الدعوي",
        "شكوي",
        "الشكوي",
        "محضر",
        "المحضر",
        "مشكله",
        "المشكله",
        "طرد",
        "فصل",
        "عقد",
        "العقد",
        "مرتب",
        "مرتبي",
        "شغل",
        "عمل",
        "رافع",
        "رفع",
        "اتاخر",
        "متاخر",
        "قديم",
        "جديد",
        "شهر",
        "شهرين",
        "شهور",
        "سنه",
        "سنتين",
        "سنين",
        "يوم",
        "يومين",
        "ايام",
        "ومحتاج",
        "وعايز",
        "والمالك",
        "والمستاجر",
    }
)
_WAW_CONJ_PREFIXES = (
    "ال",
    "ات",
    "بي",
    "ماجر",
    "محتاج",
    "عايز",
    "عند",
    "عمر",
    "شغال",
    "ساكن",
    "مقيم",
    "بشتغل",
    "اشتغل",
)


_ADDR_COLLOQUIAL_VERBS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "اتاخر",
        "اتاخرت",
        "اتفصل",
        "اتطرد",
        "اتكتب",
        "اتعمل",
        "اتلغي",
        "اتمنع",
        "اتفقوا",
        "اتسرق",
        "اتكسر",
        "بيعمل",
        "بيقول",
        "بيخصم",
        "بيطرد",
        "بيضرب",
        "بيرفض",
        "بيشتم",
        "بيهدد",
        "بيطلب",
        "بيشتغل",
    }
)
_ADDR_TOK_RE = re.compile(rf"[{_AR_LETTER}A-Za-z]+|\d+")


def _is_addr_narrative_word(word: str) -> bool:
    folded = _fold_word(word)
    if (
        folded in _ADDR_NARRATIVE_WORDS
        or folded in _ADDR_COLLOQUIAL_VERBS
        or _ADDR_COMPLAINT_VERB_RE.fullmatch(folded)
    ):
        return True
    if folded.startswith("و") and (
        folded[1:] in _ADDR_NARRATIVE_WORDS or folded[1:] in _ADDR_COLLOQUIAL_VERBS
    ):
        return True
    return False


def _address_continuation_len(segment: str) -> int:
    """Length of the valid address prefix in ``segment`` (0 if not a continuation).

    Chains consecutive known places and structured unit/named qualifiers
    without requiring commas (e.g. 'القاهرة الدور الخامس شقة 12'), while
    stopping before narrative or complaint text ('الشقة إيجار قديم...').
    """
    cleaned = segment.strip()
    if not cleaned:
        return 0
    stop = _ADDRESS_STOP_RE.search(cleaned)
    if stop is not None:
        cleaned = cleaned[: stop.start()].rstrip()
        if not cleaned:
            return 0
    lead = len(segment) - len(segment.lstrip())
    pos = 0
    n = len(cleaned)
    consumed_any = False
    while pos < n:
        # Advance past horizontal separators between chained address items.
        ws_pos = pos
        while ws_pos < n and cleaned[ws_pos] in " \t\u00a0-":
            ws_pos += 1
        if consumed_any and ws_pos == pos:
            break
        rest_win = cleaned[ws_pos : ws_pos + 120]
        if not rest_win:
            break
        place_len = _match_place_prefix_len(rest_win)
        if place_len is not None:
            pos = ws_pos + place_len
            consumed_any = True
            continue
        toks = list(itertools.islice(_ADDR_TOK_RE.finditer(cleaned, ws_pos), 4))
        if not toks:
            break
        first_f = _fold_word(toks[0].group(0))
        if first_f not in _ADDRESS_CONT_QUALIFIERS:
            break
        if first_f in _UNIT_QUALIFIERS:
            if len(toks) < 2:
                break
            nxt = toks[1].group(0)
            nxt_f = _fold_word(nxt)
            if any(ch.isdigit() for ch in nxt) or nxt_f in _ADDR_FLOOR_WORDS:
                pos = toks[1].end()
                consumed_any = True
                continue
            if (
                nxt_f == "رقم"
                and len(toks) >= 3
                and any(ch.isdigit() for ch in toks[2].group(0))
            ):
                pos = toks[2].end()
                consumed_any = True
                continue
            break
        if first_f in _FACILITY_QUALIFIERS:
            if _ADDR_COMPLAINT_VERB_RE.search(rest_win) or any(
                _is_addr_narrative_word(t.group(0)) for t in toks[1:]
            ):
                break
            if len(toks) < 2:
                break
            nxt = toks[1].group(0)
            nxt_rest = cleaned[toks[1].start() : toks[1].start() + 60]
            p_len = _match_place_prefix_len(nxt_rest)
            if p_len is not None:
                pos = toks[1].start() + p_len
                consumed_any = True
                continue
            if any(ch.isdigit() for ch in nxt) or _fold_word(nxt) in _AR_ORDINALS:
                pos = toks[1].end()
                consumed_any = True
                continue
            if _fold_word(nxt) not in {
                "العمل",
                "الشرطه",
                "البريد",
                "التامينات",
                "الصحه",
                "التموين",
                "المرور",
            } and not _is_addr_narrative_word(nxt):
                pos = toks[1].end()
                consumed_any = True
                continue
            break
        # Named address qualifier: consume qualifier + number/ordinal OR 1-3
        # non-narrative proper words.
        if len(toks) < 2:
            break
        nxt_idx = 1
        end_pos = toks[0].end()
        taken = 0
        while nxt_idx < len(toks) and taken < 3:
            t_raw = toks[nxt_idx].group(0)
            t_f = _fold_word(t_raw)
            if _is_addr_narrative_word(t_raw):
                break
            if t_f in _ADDRESS_CONT_QUALIFIERS and taken > 0:
                break
            t_slice = cleaned[toks[nxt_idx].start() : toks[nxt_idx].start() + 60]
            p_len = _match_place_prefix_len(t_slice)
            if p_len is not None:
                end_pos = toks[nxt_idx].start() + p_len
                taken += 1
                break
            end_pos = toks[nxt_idx].end()
            taken += 1
            if any(ch.isdigit() for ch in t_raw) or t_f in _ADDR_FLOOR_WORDS:
                break
            nxt_idx += 1
        if taken == 0:
            break
        pos = end_pos
        consumed_any = True
    return lead + pos if consumed_any else 0


def _is_address_continuation(segment: str) -> bool:
    return _address_continuation_len(segment) > 0


def _scan_address_segment(text: str, start: int, max_len: int = 60) -> str:
    """Scan up to ``max_len`` chars, ignoring dots in honorifics like ``د.``."""
    end_limit = min(len(text), start + max_len)
    i = start
    while i < end_limit:
        ch = text[i]
        if ch in "\n\r،,؛!?@":
            break
        if ch == "." and not _ABBR_DOT_RE.search(text[max(start, i - 4) : i + 1]):
            break
        i += 1
    return text[start:i]


def _extend_address(norm: str, end: int) -> int:
    """Append up to 8 comma- or newline-separated address continuations."""
    cur_end = end
    for _ in range(8):
        sep_m = _CONT_SEP_RE.match(norm, cur_end)
        if sep_m is None:
            break
        seg_start = sep_m.end()
        seg = _scan_address_segment(norm, seg_start).rstrip()
        if not seg:
            break
        stop = _ADDRESS_STOP_RE.search(seg)
        if stop is not None:
            clipped = seg[: stop.start()].rstrip()
            clen = _address_continuation_len(clipped)
            if clen > 0:
                cur_end = seg_start + clen
            break
        clen = _address_continuation_len(seg)
        if clen == 0:
            # Look past one short unknown comma-separated segment when a known
            # address continuation follows (e.g. "14 شارع النصر، عزبة النخل، القاهرة").
            sep_txt = sep_m.group(0)
            seg_words = seg.split()
            if (
                ("،" in sep_txt or "," in sep_txt)
                and 1 <= len(seg_words) <= 3
                and _fold_word(seg_words[0]).lstrip("و") not in _NON_ADDR_BRIDGE_STARTS
                and not any(_is_addr_narrative_word(w) for w in seg_words)
            ):
                mid_end = seg_start + len(seg)
                sep2 = _CONT_SEP_RE.match(norm, mid_end)
                if sep2 is not None and ("،" in sep2.group(0) or "," in sep2.group(0)):
                    next_start = sep2.end()
                    next_seg = _scan_address_segment(norm, next_start).rstrip()
                    if next_seg:
                        next_stop = _ADDRESS_STOP_RE.search(next_seg)
                        if next_stop is not None:
                            clipped_n = next_seg[: next_stop.start()].rstrip()
                            nlen = _address_continuation_len(clipped_n)
                            if nlen > 0:
                                cur_end = next_start + nlen
                            break
                        nlen = _address_continuation_len(next_seg)
                        if nlen > 0:
                            cur_end = next_start + nlen
                            continue
            break
        cur_end = seg_start + clen
        if clen < len(seg):
            break
    return cur_end


def _is_waw_conjunction(raw_word: str, *, strong_trigger: bool) -> bool:
    folded = _fold_word(raw_word)
    if folded in _WAW_NAME_WORDS:
        return False
    stem = _fold_word(raw_word[1:])
    if (
        folded in _NON_NAME_WORDS
        or folded in _AR_VERB_CLAUSE_WORDS
        or folded in _COLLOQUIAL_NON_NAME_WORDS
        or stem in _NON_NAME_WORDS
        or stem in _AR_VERB_CLAUSE_WORDS
        or stem in _COLLOQUIAL_NON_NAME_WORDS
        or stem in _KNOWN_AR_FIRST_NAMES
        or stem.startswith(_WAW_CONJ_PREFIXES)
    ):
        return True
    return not strong_trigger


def _trim_person_name(
    raw_name: str,
    base_start: int,
    *,
    after_role: bool = False,
    reject_al_prefix: bool = False,
    check_official_title: bool = False,
    skip_leading_titles: bool = False,
    check_first_stopword: bool = False,
    require_known_first_name: bool = False,
    ana_intro: bool = False,
    relation_trigger: bool = False,
    prep_trigger: bool = False,
    worker_trigger: bool = False,
    allow_ambig_first_bypass: bool = False,
    strong_trigger: bool = False,
    require_known_if_single_ar: bool = False,
    min_words: int = 1,
) -> tuple[int, int, str] | None:
    """Stop name capture at non-name stopwords; enforce role/title/min-word guards."""
    words = list(re.finditer(_WORD_TOKEN, raw_name))
    if not words:
        return None
    start_idx = 0
    if skip_leading_titles:
        while (
            start_idx < len(words)
            and _fold_word(words[start_idx].group(0)) in _OFFICIAL_TITLE_WORDS
        ):
            start_idx += 1
        words = words[start_idx:]
        if not words:
            return None
    first_raw = words[0].group(0)
    first_folded = _fold_word(first_raw)
    if (after_role or reject_al_prefix) and first_raw.startswith("ال"):
        return None
    if after_role and first_folded in _ROLE_BLOCKED_PREFIX_WORDS:
        return None
    if prep_trigger and first_folded in _PREP_NON_NAME_WORDS:
        return None
    if worker_trigger and first_folded in _WORKER_NON_NAME_WORDS:
        return None
    if check_official_title and first_folded in _OFFICIAL_TITLE_WORDS:
        return None
    if (after_role or prep_trigger) and first_folded in {"حكم", "مصري", "راغب"}:
        if len(words) == 1:
            return None
        next_f = _fold_word(words[1].group(0))
        if (
            next_f in _AMBIG_ROLE_NEXT_NON_NAMES
            or next_f.startswith("بال")
            or next_f in _NON_NAME_WORDS
        ):
            return None
    is_two_cap_latin = (
        len(words) >= 2
        and re.fullmatch(r"[A-Z][a-z]+", first_raw) is not None
        and re.fullmatch(r"[A-Z][a-z]+", words[1].group(0)) is not None
        and first_raw.lower() not in _ENGLISH_JOB_TITLE_WORDS
        and words[1].group(0).lower() not in _ENGLISH_JOB_TITLE_WORDS
    )
    is_known_or_compound_first = (
        first_folded in _KNOWN_AR_FIRST_NAMES
        or (
            (after_role or prep_trigger)
            and len(words) >= 2
            and first_folded in {"حكم", "مصري", "راغب"}
        )
        or (first_folded.startswith("عبد") and len(first_folded) >= 4)
        or is_two_cap_latin
    )
    if (ana_intro or require_known_first_name) and not is_known_or_compound_first:
        return None
    if not is_known_or_compound_first and _is_arabic_verb_or_clause_word(
        first_raw, allow_prefix=not strong_trigger
    ):
        return None
    if relation_trigger and (
        not is_known_or_compound_first and _is_colloquial_non_name(first_raw)
    ):
        return None
    is_weak_ambig_check = (
        ana_intro
        or relation_trigger
        or prep_trigger
        or (require_known_first_name and not worker_trigger)
    )
    if is_weak_ambig_check and first_folded in _ADJECTIVE_AMBIGUOUS_FIRST_NAMES:
        if len(words) < 2:
            return None
        w2_raw = words[1].group(0)
        w2_f = _fold_word(w2_raw)
        is_al_surname = w2_f in _AL_SURNAMES
        if not is_al_surname and (
            w2_f.startswith(("ال", "بال", "لل"))
            or (
                w2_f.startswith("ل")
                and w2_f not in _KNOWN_AR_FIRST_NAMES
                and not w2_f.startswith("لعبد")
            )
            or _is_arabic_verb_or_clause_word(w2_raw, allow_prefix=False)
            or w2_f in _NON_NAME_WORDS
            or w2_f in _AMBIG_ANA_DESC_WORDS
        ):
            return None
    effective_min = min_words
    if is_weak_ambig_check and first_folded in _ADJECTIVE_AMBIGUOUS_FIRST_NAMES:
        effective_min = 2
    elif relation_trigger or prep_trigger or worker_trigger:
        if is_known_or_compound_first:
            effective_min = max(effective_min, 2 if first_folded == "عبد" else 1)
        else:
            effective_min = 2
    check_first = (
        after_role or reject_al_prefix or check_first_stopword or effective_min > 1
    )
    has_name_second = (
        len(words) >= 2
        and (
            not words[1].group(0).startswith("ال")
            or _fold_word(words[1].group(0)) in _AL_SURNAMES
        )
        and _fold_word(words[1].group(0)) not in _NON_NAME_WORDS
        and not _is_arabic_verb_or_clause_word(words[1].group(0), allow_prefix=False)
    )
    kept: list[re.Match[str]] = []
    for idx, w in enumerate(words):
        raw_word = w.group(0)
        folded = _fold_word(raw_word)
        is_compound_allah = (
            folded == "الله"
            and bool(kept)
            and _fold_word(kept[-1].group(0)) in _ALLAH_PREFIXES
        )
        if idx > 0 and _is_arabic_verb_or_clause_word(raw_word, allow_prefix=False):
            break
        if (
            kept
            and raw_word.startswith("و")
            and _is_waw_conjunction(raw_word, strong_trigger=strong_trigger)
        ):
            break
        if idx > 0 and folded == "مسلم":
            kept.append(w)
            continue
        if idx > 0 and folded in ("عايش", "عايشه"):
            next_w = words[idx + 1].group(0) if idx + 1 < len(words) else None
            if next_w is not None and _fold_word(next_w) in _LIVING_PREPS:
                break
            kept.append(w)
            continue
        if _AR_MARKS_RE.sub("", raw_word) == "على":
            next_w = words[idx + 1].group(0) if idx + 1 < len(words) else None
            if next_w is not None:
                next_f = _fold_word(next_w)
                if next_w.startswith("ال") or next_f in _PREP_AFTER_ALA:
                    break
        elif (
            (check_first or idx > 0)
            and not is_compound_allah
            and folded in _NON_NAME_WORDS
            and not (
                idx == 0
                and allow_ambig_first_bypass
                and first_folded in _KNOWN_AR_FIRST_NAMES
                and has_name_second
            )
        ):
            break
        kept.append(w)
    if (
        require_known_if_single_ar
        and len(kept) == 1
        and re.search(rf"[{_AR_LETTER}]", kept[0].group(0))
        and not is_known_or_compound_first
    ):
        return None
    if len(kept) < effective_min:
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

        iso_dates = [(im.start(), im.end()) for im in _ISO_DATE_RE.finditer(norm)]
        for m in _PHONE_RE.finditer(norm):
            raw_phone = m.group(0)
            stripped_ph = raw_phone.lstrip()
            digits = re.sub(r"\D", "", raw_phone)
            is_leading_zero_mobile = (
                len(digits) == 11 and re.match(r"^01[0125]", stripped_ph) is not None
            )
            if not is_leading_zero_mobile and any(
                ds < m.end() and m.start() < de for ds, de in iso_dates
            ):
                continue
            if _DATE_FULL_RE.match(raw_phone) or (
                _DATE_TAIL_RE.match(raw_phone)
                and _DAY_PREFIX_RE.search(norm[max(0, m.start() - 4) : m.start()])
            ):
                continue
            if 9 <= len(digits) <= 15:
                is_explicit_mobile = bool(
                    re.match(
                        r"^(?:(?:\+|00|0)?20[\s\-\u2010-\u2014./]{0,4})?01[0125]",
                        stripped_ph,
                    )
                    or re.match(
                        r"^(?:\+|00|0)20[\s\-\u2010-\u2014./]{0,4}1[0125]",
                        stripped_ph,
                    )
                )
                if not is_explicit_mobile and (
                    _PHONE_NON_PHONE_REF_BEFORE_RE.search(
                        norm[max(0, m.start() - 32) : m.start()]
                    )
                    or (
                        len(digits) == 10
                        and not stripped_ph.startswith(("+", "0", "("))
                        and (
                            _PHONE_CURRENCY_AFTER_RE.search(
                                norm[m.end() : m.end() + 16]
                            )
                            or bool(
                                re.fullmatch(
                                    r"1[0125][ \t\u00a0\-\u2010-\u2014]+"
                                    r"(?:19|20)\d{2}[ \t\u00a0\-\u2010-\u2014]+"
                                    r"(?:19|20)\d{2}",
                                    stripped_ph,
                                )
                            )
                        )
                    )
                ):
                    continue
                spans.append(
                    Span(
                        entity_type=EntityType.PHONE,
                        start=m.start(),
                        end=m.end(),
                        text=text[m.start() : m.end()],
                    )
                )

        spans.extend(_find_emails(norm, text))

        # Keep car-plate intervals sorted for O(log C) overlap checks.
        pl_starts: list[int] = []
        pl_ends: list[int] = []

        def _overlaps_plate(start: int, end: int) -> bool:
            i = bisect.bisect_left(pl_starts, start)
            if i > 0 and pl_ends[i - 1] > start:
                return True
            return i < len(pl_starts) and pl_starts[i] < end

        for m in _CAR_PLATE_RE.finditer(norm):
            before = norm[max(0, m.start() - 25) : m.start()]
            if _LEGAL_REF_BEFORE_PLATE_RE.search(before):
                continue
            has_cue = _VEHICLE_CUE_PREFIX_RE.search(before) is not None
            raw_letters = m.group("letters")
            letter_tokens = re.findall(rf"[{_AR_LETTER}]", raw_letters)
            letters_folded = _fold_word("".join(letter_tokens))
            if not has_cue and _PLATE_INV_ANY_RE.search(m.group(0)) is None:
                if letters_folded in _PLATE_ABBREV_BLOCK:
                    continue
                if len(letter_tokens) >= 2 and _fold_word(letter_tokens[1]) == "و":
                    if (
                        _PLATE_NON_VEHICLE_BEFORE_RE.search(before)
                        or _PLATE_CURRENCY_AFTER_RE.search(norm[m.end() : m.end() + 16])
                        or (
                            len(letter_tokens) == 2
                            and re.match(r"^(?:19|20)\d{2}$", m.group("digits"))
                        )
                    ):
                        continue
                if _PLATE_NON_VEHICLE_BEFORE_RE.search(
                    before
                ) or _PLATE_CURRENCY_AFTER_RE.search(norm[m.end() : m.end() + 16]):
                    continue
            # Reject uncued 2-letter plates attached to digits with no separator
            # (e.g. old-law hit "ب و174"), while keeping cued or ZWC plates.
            if (
                len(letter_tokens) == 2
                and not m.group("sep")
                and len(m.group("digits")) == 3
                and not has_cue
                and _PLATE_INV_ANY_RE.search(m.group(0)) is None
            ):
                continue
            pl_starts.append(m.start())
            pl_ends.append(m.end())
            spans.append(
                Span(
                    entity_type=EntityType.CAR_PLATE,
                    start=m.start(),
                    end=m.end(),
                    text=text[m.start() : m.end()],
                )
            )
        for m in _CAR_PLATE_REV_RE.finditer(norm):
            if _overlaps_plate(m.start(), m.end()):
                continue
            before = norm[max(0, m.start() - 25) : m.start()]
            if _LEGAL_REF_BEFORE_PLATE_RE.search(before):
                continue
            has_cue = _VEHICLE_CUE_PREFIX_RE.search(before) is not None
            letter_tokens = re.findall(rf"[{_AR_LETTER}]", m.group("letters"))
            letters_folded = _fold_word("".join(letter_tokens))
            if not has_cue and _PLATE_INV_ANY_RE.search(m.group(0)) is None:
                if letters_folded in _PLATE_ABBREV_BLOCK:
                    continue
                if len(letter_tokens) >= 2 and _fold_word(letter_tokens[1]) == "و":
                    if (
                        _PLATE_NON_VEHICLE_BEFORE_RE.search(before)
                        or _PLATE_CURRENCY_AFTER_RE.search(norm[m.end() : m.end() + 16])
                        or (
                            len(letter_tokens) == 2
                            and re.match(r"^(?:19|20)\d{2}$", m.group("digits"))
                        )
                    ):
                        continue
                if _PLATE_NON_VEHICLE_BEFORE_RE.search(
                    before
                ) or _PLATE_CURRENCY_AFTER_RE.search(norm[m.end() : m.end() + 16]):
                    continue
            pos = bisect.bisect_left(pl_starts, m.start())
            pl_starts.insert(pos, m.start())
            pl_ends.insert(pos, m.end())
            spans.append(
                Span(
                    entity_type=EntityType.CAR_PLATE,
                    start=m.start(),
                    end=m.end(),
                    text=text[m.start() : m.end()],
                )
            )
        for m in _CAR_PLATE_CUE_RE.finditer(norm):
            p_grp = "plate" if m.group("plate") is not None else "plate_rev"
            p_start, p_end = m.start(p_grp), m.end(p_grp)
            if not _overlaps_plate(p_start, p_end):
                pos = bisect.bisect_left(pl_starts, p_start)
                pl_starts.insert(pos, p_start)
                pl_ends.insert(pos, p_end)
                spans.append(
                    Span(
                        entity_type=EntityType.CAR_PLATE,
                        start=p_start,
                        end=p_end,
                        text=text[p_start:p_end],
                    )
                )

        # Guard address spans against already-detected structured spans
        # (national IDs, phones, emails, car plates) in O(A + S) time.
        structured = sorted(spans, key=lambda s: (s.start, s.end))
        s_idx = 0
        s_count = len(structured)

        # Neutralize "عن طريق" / "سلوك طريق" with equal-length Arabic semicolons
        # so offsets match `text` 1-to-1 and preceding addresses stop before it.
        addr_norm = _AN_TAREEQ_RE.sub(lambda m: "؛" * len(m.group(0)), norm)
        addr_pos = 0
        while True:
            m = _ADDRESS_KW_RE.search(addr_norm, addr_pos)
            if m is None:
                break
            while s_idx < s_count and structured[s_idx].end <= m.start():
                s_idx += 1
            if s_idx < s_count and structured[s_idx].start <= m.start():
                addr_pos = structured[s_idx].end
                continue
            body_start = m.end()
            body_raw = _scan_address_segment(addr_norm, body_start)
            stop = _ADDRESS_STOP_RE.search(body_raw)
            if stop is not None:
                body_raw = body_raw[: stop.start()]
            body = body_raw.rstrip()
            has_num = m.group("num") is not None
            if (len(body) >= 2 or body.isdigit()) and not _is_generic_address_head(
                m.group("kw"), body, has_leading_num=has_num
            ):
                base_end = body_start + len(body)
                end = (
                    base_end
                    if stop is not None
                    else _extend_address(addr_norm, base_end)
                )
                clipped = (
                    structured[s_idx].start
                    if s_idx < s_count and m.start() < structured[s_idx].start < end
                    else None
                )
                if clipped is not None:
                    end = m.start() + len(
                        addr_norm[m.start() : clipped].rstrip(" \t\u00a0،,؛:-")
                    )
                rem_body = addr_norm[m.end("kw") : end].strip()
                if (
                    len(rem_body) >= 2 or rem_body.isdigit()
                ) and not _is_generic_address_head(
                    m.group("kw"),
                    rem_body,
                    has_leading_num=has_num,
                ):
                    spans.append(
                        Span(
                            entity_type=EntityType.ADDRESS,
                            start=m.start(),
                            end=end,
                            text=text[m.start() : end],
                        )
                    )
                    # Resume address continuation after embedded phone/email
                    # spans (including when the first span stopped right before
                    # the structured span, e.g. "... الدور الخامس 01122334455 شقة 5"
                    # or "... sara.m@gmail.com. شقة 5").
                    resume_s = (
                        s_idx
                        if clipped is not None
                        or (
                            s_idx < s_count
                            and structured[s_idx].start >= end
                            and addr_norm[end : structured[s_idx].start].strip(
                                " \t\u00a0،,؛:-."
                            )
                            == ""
                        )
                        else None
                    )
                    if resume_s is not None:
                        cur_s = resume_s
                        while True:
                            resume = structured[cur_s].end
                            while resume < len(addr_norm) and addr_norm[resume] in (
                                " \t\u00a0،,:-."
                            ):
                                resume += 1
                            tail_seg = _scan_address_segment(addr_norm, resume).rstrip()
                            if not tail_seg:
                                addr_pos = structured[cur_s].end
                                break
                            tail_len = _address_continuation_len(tail_seg)
                            if tail_len <= 0:
                                addr_pos = structured[cur_s].end
                                break
                            if tail_len == len(tail_seg):
                                tail_end = _extend_address(addr_norm, resume + tail_len)
                            else:
                                tail_end = resume + tail_len
                            next_s = cur_s + 1
                            while next_s < s_count and structured[next_s].end <= resume:
                                next_s += 1
                            next_clipped = False
                            if (
                                next_s < s_count
                                and resume < structured[next_s].start < tail_end
                            ):
                                tail_end = resume + len(
                                    addr_norm[resume : structured[next_s].start].rstrip(
                                        " \t\u00a0،,؛:-"
                                    )
                                )
                                next_clipped = True
                            elif (
                                next_s < s_count
                                and structured[next_s].start >= tail_end
                                and addr_norm[
                                    tail_end : structured[next_s].start
                                ].strip(" \t\u00a0،,:-")
                                == ""
                            ):
                                next_clipped = True
                            if (
                                tail_end > resume
                                and _address_continuation_len(
                                    addr_norm[resume:tail_end]
                                )
                                > 0
                            ):
                                spans.append(
                                    Span(
                                        entity_type=EntityType.ADDRESS,
                                        start=resume,
                                        end=tail_end,
                                        text=text[resume:tail_end],
                                    )
                                )
                            if next_clipped:
                                cur_s = next_s
                                s_idx = cur_s
                                continue
                            addr_pos = tail_end
                            break
                    else:
                        addr_pos = end
                else:
                    addr_pos = m.end("kw")
            else:
                addr_pos = m.end("kw")

        # Keep sorted ADDRESS start offsets for O(log A) person-vs-address trim.
        addr_starts = sorted(
            sp.start for sp in spans if sp.entity_type is EntityType.ADDRESS
        )

        # Keep disjoint person intervals sorted by start for O(log N) overlap checks.
        p_starts: list[int] = []
        p_ends: list[int] = []

        def _overlaps_person(start: int, end: int) -> bool:
            i = bisect.bisect_left(p_starts, start)
            if i > 0 and p_ends[i - 1] > start:
                return True
            return i < len(p_starts) and p_starts[i] < end

        def _trim_at_address(start: int, end: int) -> int:
            ai = bisect.bisect_right(addr_starts, start)
            if ai < len(addr_starts) and addr_starts[ai] < end:
                end = addr_starts[ai]
            while end > start and text[end - 1] in " \t\u00a0،,:-":
                end -= 1
            return end

        def _emit_person(start: int, end: int) -> bool:
            end = _trim_at_address(start, end)
            if end <= start or _overlaps_person(start, end):
                return False
            pos = bisect.bisect_left(p_starts, start)
            p_starts.insert(pos, start)
            p_ends.insert(pos, end)
            spans.append(
                Span(
                    entity_type=EntityType.PERSON,
                    start=start,
                    end=end,
                    text=text[start:end],
                )
            )
            return True

        person_specs = (
            (
                _ROLE_PERSON_RE,
                True,
                False,
                False,
                False,
                True,
                False,
                False,
                False,
                False,
                False,
                False,
                True,
                False,
                1,
            ),
            (
                _BARE_LAWYER_PERSON_RE,
                True,
                False,
                False,
                False,
                True,
                True,
                False,
                False,
                False,
                False,
                False,
                False,
                False,
                1,
            ),
            (
                _WORKER_ROLE_PERSON_RE,
                True,
                False,
                False,
                False,
                True,
                True,
                False,
                False,
                False,
                True,
                False,
                False,
                False,
                1,
            ),
            (
                _HONORIFIC_PERSON_RE,
                False,
                False,
                False,
                True,
                True,
                False,
                False,
                False,
                False,
                False,
                True,
                True,
                False,
                1,
            ),
            (
                _SELF_INTRO_ANA_RE,
                False,
                True,
                True,
                False,
                True,
                False,
                True,
                False,
                False,
                False,
                True,
                False,
                False,
                1,
            ),
            (
                _EXPLICIT_SELF_INTRO_RE,
                False,
                False,
                True,
                False,
                True,
                False,
                False,
                False,
                False,
                False,
                True,
                False,
                True,
                1,
            ),
            (
                _STRICT_KNOWN_FIRST_RE,
                False,
                False,
                True,
                False,
                True,
                True,
                False,
                False,
                False,
                False,
                False,
                False,
                False,
                1,
            ),
            (
                _RELATION_PERSON_RE,
                False,
                False,
                True,
                False,
                True,
                True,
                False,
                True,
                False,
                False,
                False,
                False,
                False,
                1,
            ),
            (
                _PREPOSITION_PERSON_RE,
                False,
                True,
                True,
                False,
                True,
                True,
                False,
                False,
                True,
                False,
                False,
                False,
                False,
                1,
            ),
        )
        for (
            pattern,
            after_role,
            reject_al_prefix,
            check_official_title,
            skip_leading_titles,
            check_first_stopword,
            require_known_first_name,
            ana_intro,
            relation_trigger,
            prep_trigger,
            worker_trigger,
            allow_ambig_first_bypass,
            strong_trigger,
            require_known_if_single_ar,
            min_words,
        ) in person_specs:
            for m in pattern.finditer(text):
                local_req_known = require_known_first_name
                local_reject_al = reject_al_prefix
                local_strong = strong_trigger
                if pattern is _HONORIFIC_PERSON_RE:
                    raw_hdr = m.group(0).strip()
                    trigger = _fold_word(raw_hdr.rstrip(":/").strip().lstrip("وف"))
                    if trigger == "السيد" and ":" not in raw_hdr and "/" not in raw_hdr:
                        prev_w = re.search(
                            rf"([{_AR_LETTER}]+)[ \t\u00a0]+$",
                            text[max(0, m.start() - 24) : m.start()],
                        )
                        if (
                            prev_w is not None
                            and _fold_word(prev_w.group(1)) in _KNOWN_AR_FIRST_NAMES
                        ):
                            continue
                    if trigger == "الحاجه":
                        if _HAJJA_PRE_RE.search(
                            text[max(0, m.start() - 12) : m.start()]
                        ) or _HAJJA_POST_RE.match(m.group("name")):
                            continue
                    if trigger in ("الحاج", "الحاجه"):
                        local_req_known = True
                        local_strong = False
                        first_tok = re.match(_WORD_TOKEN, m.group("name"))
                        if first_tok is None or _is_colloquial_non_name(
                            first_tok.group(0)
                        ):
                            continue
                    if trigger in ("د.", "أ.", "م.", "ا."):
                        local_req_known = True
                        local_reject_al = True
                        local_strong = False
                elif _overlaps_person(m.start(), m.start() + 1):
                    continue
                trimmed = _trim_person_name(
                    m.group("name"),
                    m.start("name"),
                    after_role=after_role,
                    reject_al_prefix=local_reject_al,
                    check_official_title=check_official_title,
                    skip_leading_titles=skip_leading_titles,
                    check_first_stopword=check_first_stopword,
                    require_known_first_name=local_req_known,
                    ana_intro=ana_intro,
                    relation_trigger=relation_trigger,
                    prep_trigger=prep_trigger,
                    worker_trigger=worker_trigger,
                    allow_ambig_first_bypass=allow_ambig_first_bypass,
                    strong_trigger=local_strong,
                    require_known_if_single_ar=require_known_if_single_ar,
                    min_words=min_words,
                )
                if trimmed is None:
                    continue
                if pattern is _PREPOSITION_PERSON_RE and m.group(0).lstrip(
                    "وف"
                ).startswith("باسم"):
                    val_words = trimmed[2].split()
                    if val_words and all(_fold_word(w) == "باسم" for w in val_words):
                        continue
                start, end, _ = trimmed
                if not _emit_person(start, end):
                    continue
                # Emit chained people after "و" when the token starts with a
                # known unambiguous first name (e.g. "الأستاذ أحمد ومحمود حضروا").
                cur_end = end
                for _ in range(4):
                    cm = _WAW_CHAIN_RE.match(text, cur_end)
                    if cm is None:
                        break
                    rest = cm.group("name")
                    rest_base = cm.start("name")
                    w_tokens = list(re.finditer(_WORD_TOKEN, rest))
                    if not w_tokens:
                        break
                    w0 = w_tokens[0].group(0)
                    w0_f = _fold_word(w0)
                    if (
                        _fold_word("و" + w0) in _WAW_NAME_WORDS
                        or w0_f not in _KNOWN_AR_FIRST_NAMES
                        or (w0_f in _ADJECTIVE_AMBIGUOUS_FIRST_NAMES and w0_f != "علي")
                        or _AR_MARKS_RE.sub("", w0) == "على"
                    ):
                        break
                    if w0_f == "علي" and len(w_tokens) >= 2:
                        w1 = w_tokens[1].group(0)
                        w1_f = _fold_word(w1)
                        if (
                            w1.startswith("ال")
                            or w1_f in _PREP_AFTER_ALA
                            or w1_f in {"مدار", "فكره"}
                        ):
                            break
                    sub = _trim_person_name(
                        rest,
                        rest_base,
                        check_first_stopword=True,
                        min_words=1,
                    )
                    if sub is None:
                        break
                    sub_start, sub_end, _ = sub
                    if not _emit_person(sub_start, sub_end):
                        break
                    cur_end = sub_end

        spans.sort(key=lambda s: (s.start, s.end))
        return spans
