"""Rule-based PII detector for outbound LLM redaction (SCRUM-483, SCRUM-529).

Implements ``services.llm.redaction.detector.Detector`` for Egyptian
national IDs, phone numbers, emails, addresses, named persons, case numbers,
and IBANs.
"""

from __future__ import annotations

import bisect
import re

from services.llm.redaction.detector import Span
from services.llm.redaction.labels import EntityType
from services.llm.redaction.normalize import to_ascii_digits

# Horizontal whitespace, NBSP, ASCII/Unicode dashes, and invisible/bidi marks
# commonly inserted around IBANs by RTL editors and bank apps.
_IBAN_SEP_CHARS = frozenset(
    " \t\u00a0-\u2010\u2011\u2012\u2013\u2014\u200b\u200c\u200d\u200e\u200f\u061c\ufeff"
)
_IBAN_SEP = r"[ \t\u00a0\u2010-\u2014\u200b-\u200f\u061c\ufeff\-]{0,3}"

# Egyptian IBAN (EG + 27 digits, no MOD-97 requirement so check-digit typos and
# synthetic test numbers are still redacted fail-closed).
_EG_IBAN_RE = re.compile(
    rf"(?<![A-Za-z0-9])[Ee]{_IBAN_SEP}[Gg](?:{_IBAN_SEP}\d){{27}}(?![A-Za-z0-9])"
)
# Mistyped Egyptian IBAN (missing/extra digit) accepted only with an explicit cue.
# Absorb invisible marks inside unbroken 25-28 digit runs (and allow separator
# right after EG) so a trailing amount after a space is never swallowed while
# ZWSP-split tails stay redacted.
_EG_IBAN_INV = r"[\u200b-\u200f\u061c\ufeff]{0,3}"
_EG_IBAN_CUED_RE = re.compile(
    rf"(?<![A-Za-z0-9])[Ee]{_IBAN_SEP}[Gg]{_IBAN_SEP}"
    rf"\d(?:{_EG_IBAN_INV}\d){{24,27}}(?![A-Za-z0-9])"
    rf"|(?<![A-Za-z0-9])[Ee]{_IBAN_SEP}[Gg](?:{_IBAN_SEP}\d){{25,28}}(?![A-Za-z0-9])"
)

# ISO-13616 IBAN lengths by country code (excluding "EG", handled by _EG_IBAN_RE).
_ISO_IBAN_LENGTHS: dict[str, int] = {
    "AD": 24,
    "AE": 23,
    "AL": 28,
    "AT": 20,
    "AZ": 28,
    "BA": 20,
    "BE": 16,
    "BG": 22,
    "BH": 22,
    "BI": 27,
    "BR": 29,
    "BY": 28,
    "CH": 21,
    "CR": 22,
    "CY": 28,
    "CZ": 24,
    "DE": 22,
    "DJ": 27,
    "DK": 18,
    "DO": 28,
    "EE": 20,
    "ES": 24,
    "FI": 18,
    "FK": 18,
    "FO": 18,
    "FR": 27,
    "GB": 22,
    "GE": 22,
    "GI": 23,
    "GL": 18,
    "GR": 27,
    "GT": 28,
    "HN": 28,
    "HR": 21,
    "HU": 28,
    "IE": 22,
    "IL": 23,
    "IQ": 23,
    "IS": 26,
    "IT": 27,
    "JO": 30,
    "KW": 30,
    "KZ": 20,
    "LB": 28,
    "LC": 32,
    "LI": 21,
    "LT": 20,
    "LU": 20,
    "LV": 21,
    "LY": 25,
    "MC": 27,
    "MD": 24,
    "ME": 22,
    "MK": 19,
    "MN": 20,
    "MR": 27,
    "MT": 31,
    "MU": 30,
    "NI": 28,
    "NL": 18,
    "NO": 15,
    "OM": 23,
    "PK": 24,
    "PL": 28,
    "PS": 29,
    "PT": 25,
    "QA": 29,
    "RO": 24,
    "RS": 22,
    "RU": 33,
    "SA": 24,
    "SC": 31,
    "SD": 18,
    "SE": 24,
    "SI": 19,
    "SK": 24,
    "SM": 27,
    "SO": 23,
    "ST": 25,
    "SV": 28,
    "TL": 23,
    "TN": 24,
    "TR": 26,
    "UA": 29,
    "VA": 22,
    "VG": 24,
    "XK": 20,
    "YE": 30,
}

_INTL_IBAN_PREFIX_RE = re.compile(
    rf"(?<![A-Za-z0-9])([A-Za-z]{{2}}){_IBAN_SEP}(\d){_IBAN_SEP}(\d)"
)

# Egyptian lawsuit / police-report case numbers (SCRUM-529):
_HSEP_CHARS = frozenset(" \t\u00a0\u200b\u200c\u200d\u200e\u200f\u061c\ufeff")
_HSEP_STRIP = "".join(_HSEP_CHARS)
_HSEP_CAP = r"[ \t\u00a0\u200b-\u200f\u061c\ufeff]{1,16}"
_HSEP_OPT_CAP = r"[ \t\u00a0\u200b-\u200f\u061c\ufeff]{0,16}"
_ARABIC_MARK_OPT = r"[\u064b-\u065f\u0670\u0640\u200b-\u200f\u061c\ufeff]*"

# Form A: "<digits>[/<digits>] [ل]سنة <1-3d> ق|قضائية" (checked FIRST) or
# "<digits>[/<digits>] [ل]سنة/عام <2 or 4-digit year>".
_CASE_NUMBER_YEAR_RE = re.compile(
    rf"(?<![\d/])\d{{1,7}}(?:{_HSEP_OPT_CAP}/{_HSEP_OPT_CAP}\d{{1,7}})?{_HSEP_OPT_CAP}"
    rf"(?:(?:ل{_ARABIC_MARK_OPT})?س{_ARABIC_MARK_OPT}ن{_ARABIC_MARK_OPT}[ةه]"
    rf"{_ARABIC_MARK_OPT}{_HSEP_CAP}\d{{1,3}}{_HSEP_OPT_CAP}"
    rf"(?:ق|(?:ال)?ق{_ARABIC_MARK_OPT}ض{_ARABIC_MARK_OPT}ا{_ARABIC_MARK_OPT}"
    rf"ئ{_ARABIC_MARK_OPT}ي{_ARABIC_MARK_OPT}[ةه])(?!\w)"
    rf"|(?:ل{_ARABIC_MARK_OPT})?(?:س{_ARABIC_MARK_OPT}ن{_ARABIC_MARK_OPT}[ةه]"
    rf"|ع{_ARABIC_MARK_OPT}ا{_ARABIC_MARK_OPT}م){_ARABIC_MARK_OPT}"
    rf"{_HSEP_CAP}(?:(?:19|20)\d{{2}}|\d{{2}})(?!\d))"
)
_COORD_FIRST_NUM_RE = re.compile(
    rf"(?<![\d/])(\d{{1,7}}(?:{_HSEP_OPT_CAP}/{_HSEP_OPT_CAP}\d{{1,7}})?)"
    rf"{_HSEP_OPT_CAP}(?:و{_HSEP_OPT_CAP}|،{_HSEP_OPT_CAP})$"
)
# Form B: "<digits>/<year>" or RTL "<year>/<digits>" gated by explicit case context.
_CASE_NUMBER_SLASH_RE = re.compile(
    rf"(?<![\d/])"
    rf"(?:\d{{1,7}}{_HSEP_OPT_CAP}/{_HSEP_OPT_CAP}(?:19|20)\d{{2}}"
    rf"|\d{{1,7}}{_HSEP_OPT_CAP}/{_HSEP_OPT_CAP}\d{{2}}"
    rf"|(?:19|20)\d{{2}}{_HSEP_OPT_CAP}/{_HSEP_OPT_CAP}\d{{1,7}})"
    rf"(?!\d)(?!{_HSEP_OPT_CAP}/\d)"
)
_DATE_CUE_RE = re.compile(r"(?:^|\W)(?:ب?تاريخ|يوم|ل?شهر)$")
_MONTH_CUE_RE = re.compile(r"(?:^|\W)ل?شهر$")
_LIST_JOIN_RE = re.compile(
    r"^(?:[ \t\u00a0]+(?:ق|(?:ال)?قضائيه))?[\s\u00a0،و\-]+(?:و?ب?رقم[\s\u00a0:]*)?$"
)
_LIST_ITEM_LEAD_RE = re.compile(r"^[\s\u00a0و\-]*(?:و?ب?رقم[\s\u00a0:]*)?(?:\d|$)")
_LIST_JUD_OPT = r"(?:[ \t\u00a0]+(?:ق|(?:ال)?قضائي[ةه]))?"
_LIST_TAIL_CITATION_RE = re.compile(
    rf"(?:{_CASE_NUMBER_YEAR_RE.pattern}|{_CASE_NUMBER_SLASH_RE.pattern})"
    rf"{_LIST_JUD_OPT}[ \t\u00a0]*$"
)
_LIST_PREV_CITATION_RE = re.compile(
    rf"(?:{_CASE_NUMBER_YEAR_RE.pattern}|{_CASE_NUMBER_SLASH_RE.pattern})"
    rf"{_LIST_JUD_OPT}[ \t\u00a0،و\-]+(?:و?ب?رقم[\s\u00a0:]*)?$"
)

# Do NOT include ":" so form headers like "رقم الدعوى: ٢٣٤٥ لسنة ٢٠٢٥" keep context.
_HARD_SPLIT_RE = re.compile(r"[\n.؛!?؟]")
_ARABIC_FOLD_TABLE = str.maketrans(
    {"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي"}
)
_ARABIC_MARKS_RE = re.compile(r"[\u064b-\u065f\u0670\u0640]")
_PROCLITIC = r"(?:[وف]?(?:[بلك]?ال|لل|[بلك])?)"
_IBAN_CUE_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}"
    r"(?:ايبان|iban|حساب(?:ي|ه|ها|نا)?(?:\s+بنكي|\s+البنكي|\s+رقم)?"
    r"|رقم\s+(?:ال)?(?:ايبان|iban|حساب))(?:\s+رقم)?$",
    re.I,
)
_POSS = r"(?:[يه]|ها|نا)"

_LAW_CTX_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}"
    r"(?:قانونين|قانون|قوانين|قرارين|قرار|قرارات|مرسومين|مرسوم|مراسيم"
    r"|لائحتين|لايحتين|لائحه|لايحه|لوائح|كتاب\s+(?:ال)?دوري"
    r"|اتفاقيه|اتفاقيات|معاهده|معاهدات|تعميم|منشور|دستور)(?!\w)"
)
# Statutory/executive decisions (never overridden silently on Turn 2).
_STATUTORY_LAW_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}"
    r"(?:قانونين|قانون|قوانين|مرسومين|مرسوم|مراسيم"
    r"|لائحتين|لايحتين|لائحه|لايحه|لوائح|كتاب\s+(?:ال)?دوري"
    r"|اتفاقيه|اتفاقيات|معاهده|معاهدات|تعميم|منشور|دستور"
    r"|قرار(?:ين|ات)?\s+(?:ال)?(?:وزير|رئيس|جمهور|مجلس|محافظ|وزراء|هيئه|جهه"
    r"|وزاري[ه]?|جمهوري[ه]?|رئاسي[ه]?|تنفيذي[ه]?|تنظيمي[ه]?))(?!\w)"
)
_CASE_NOUNS = (
    rf"(?:دعوي|دعاوي|دعوا{_POSS}|دعويين"
    rf"|قضيه|قضايا|قضيت{_POSS}|قضيتين"
    rf"|محضر|محاضر|محضر{_POSS}|محضرين"
    rf"|جنحه|جنح|جنحتين|جنايه|جنايات|جنايتين"
    rf"|طعن|طعون|طعن{_POSS}|طعنين"
    rf"|استئناف|استيناف|استئناف{_POSS}|استيناف{_POSS}"
    rf"|شكوي|شكوا{_POSS}|شكاوي|شكويتين"
    rf"|اشكال|تظلم|تظلمات|تظلم{_POSS}|حصر|عريضه|بلاغ|بلاغ{_POSS}"
    r"|مقيده|مقيد|قيدت|امر\s+اداء)"
)
_CASE_CTX_RE = re.compile(rf"(?<!\w){_PROCLITIC}{_CASE_NOUNS}(?!\w)")
_CASE_OVERRIDE_RE = _CASE_CTX_RE
# No trailing \s* quantifiers: callers always rstrip() before matching `$`,
# eliminating cubic/quadratic backtracking completely.
_NUM_TAIL = r"(?:[ \t]+(?:و?ب?ارقام|و?ب?رقمي|و?ب?رقم))?"
_PROS_ADJ = r"(?:[ \t]+(?:العام[ةه]|الاداري[ةه]|الكلي[ةه]|الجزئي[ةه]|العسكري[ةه]))?"
_DIRECT_OVERRIDE_RE = re.compile(
    rf"(?<!\w)(?:"
    rf"(?:في|عن|علي|بخصوص|امام|ضد)[ \t]+{_PROCLITIC}{_CASE_NOUNS}"
    rf"|{_PROCLITIC}{_CASE_NOUNS}"
    rf"|{_PROCLITIC}قرار[ \t]+الطعن"
    rf"|{_PROCLITIC}حكم(?:[ \t]+الصادر)?"
    rf"|{_PROCLITIC}قرار[ \t]+النياب[ةه]{_PROS_ADJ}"
    rf"){_NUM_TAIL}$"
)
_DIRECT_CASE_OR_NUM_RE = re.compile(
    rf"(?<!\w)(?:"
    rf"{_PROCLITIC}{_CASE_NOUNS}{_NUM_TAIL}"
    rf"|{_PROCLITIC}حكم(?:[ \t]+الصادر)?[ \t]+و?ب?رقم"
    rf"|(?:و?ب?)رقم|ارقام|رقمي"
    rf")$"
)
_AFTER_JUDGMENT_COURT_RE = re.compile(r"^\s*من\s+محكم[ةه](?!\w)")
_JUDGMENT_BEFORE_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}حكم(?:[ \t]+الصادر)?[ \t]+و?ب?رقم$"
)
_LAW_TITLE_PREFIX_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}(?:قانون|قوانين|قانونين|مرسوم|مراسيم|مرسومين"
    r"|لائحه|لايحه|لوائح|لائحتين|لايحتين"
    r"|قرار(?:ين|ات)?[ \t]+(?:(?:ال)?(?:وزاري[ه]?|جمهوري[ه]?|رئاسي[ه]?|تنفيذي[ه]?"
    r"|تنظيمي[ه]?)|وزير|رئيس|مجلس|محافظ))"
    r"(?:[^\n.؛!?؟]{0,160}"
    r"(?:في[ \t]+شان|بشان|انشاء|احكام|(?:ال)?دوائر[^\n.؛!?؟]{0,40}))?[ \t]*"
    r"(?:(?:تنظيم|حالات|محكمه|واجراءات|اجراءات|بشان|اصدار|انشاء|تعديل|حمايه|بعض|احكام|هيئه"
    r"|و?(?:ال)?(?:استئناف|استيناف|طعن|طعون|تظلم|تظلمات|شكاوي|دعاوي|قضايا"
    r"|جنح|جنايات))[ \t]+)*$"
)
_BARE_YEAR_WORD_RE = re.compile(r"(?:عام|(?<!ل)سنه)")
_TWO_DIGIT_YEAR_TAIL_RE = re.compile(rf"(?:سنه|عام){_HSEP_CAP}\d{{2}}$")
_STATUTE_TITLE_NOUN_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}(?:طعن|طعون|طعنين|تظلم|تظلمات|اشكال|استئناف|استيناف"
    r"|دعاوي|قضايا|شكاوي|محاضر|جنحه|جنح|جنايه|جنايات)(?!\w)"
)
_CASE_TOPIC_WORDS = (
    r"(?:ال)?(?:عمال|عمالي[ه]?|مدني[ه]?|اداري[ه]?|جنح[ه]?|جناي(?:ات|ه)?|اسر[هة]"
    r"|نفق[هة]|تبديد|شرط[هة]|مستانف|تجاري[ه]?|ضريبي[ه]?|ايجار|سرق[هة]|نصب"
    r"|شيك|قتل|ضرب|تعويض|فصل|اول|ثاني|شمال|جنوب|شرق|غرب|كلي[ه]?|جزئي[ه]?"
    r"|مقيد[ه]?|برقم|رقم|ارقام|رقمي|قيدت)"
)
_TOPIC_SLASH_CUE_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}{_CASE_NOUNS}(?:[ \t]+{_CASE_TOPIC_WORDS}){{1,2}}(?!\w)$"
)
_TOPIC_YEAR_BETWEEN_RE = re.compile(
    rf"^{_CASE_TOPIC_WORDS}(?:[ \t]+{_CASE_TOPIC_WORDS})?$"
)
_BOUNDARY_CASE_ACCOUNT_RE = re.compile(
    r"^(?:ال)?(?:دعو[يا]|قضي[هت]|محضر|جنح[هت]|جناي[هت]|طعن|استئناف|استيناف"
    r"|شكو[يات]|بلاغ|تظلم|اشكال|حصر|عريض[هت]|ملف|حساب|ايبان|ايميل"
    r"|تليفون|موبايل|هاتف|بريد)(?:ي|ه|ها|نا|هم)?$"
)
# Indefinite court/division suffixes (avoids definite statutory adjectives like
# "القانون ... المدني" / "التجاري").
_COURT_SUFFIX_RE = re.compile(
    r"^\s*(?:عمال|مدني|جنح|اداري|جنايات|اسره|تجاري|مستانف"
    r"|جزئي|جزئيه|كلي|كليه|اقتصادي|اقتصاديه|نقض|احوال|تنفيذ|شرعي|اموال)(?!\w)"
)

# Egyptian National ID: 14 digits starting with 2 (1900s) or 3 (2000s),
# YY MM (01-12) DD (01-31) GG (01-35 or 88) + 5 digits.
_NATIONAL_ID_RE = re.compile(
    r"(?<!\d)"
    r"[23]\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])"
    r"(?:0[1-9]|[12]\d|3[0-5]|88)\d{5}"
    r"(?!\d)"
)

# Egyptian mobile numbers: 010/011/012/015 + 8 digits, optional +20 / 0020 / 020 / 20.
_PHONE_RE = re.compile(
    r"(?<!\d)"
    r"(?:(?:\+|00|0)?20[\s-]?)?0?1[0125](?:[\s-]?\d){8}"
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
    r"(?:(?!\b(?:وهاتف|وبريد|ورقم|والرقم|والبريد|والهاتف"
    r"|وحساب|وحسابي|وحسابه|وحسابها|وآيبان|وايبان|والآيبان|والايبان"
    r"|والدعوى|والدعوي|والقضية|والقضيه|والمحضر)\b)[^\n،؛.!?@]){1,60}"
)
_ADDRESS_PREFIX_RE = re.compile(
    r"^(?:شارع|ش\.?|طريق|ميدان|حي|قرية|قريه|عمارة|عماره|برج)\s+"
)

_WORD_TOKEN = r"[A-Za-z\u0621-\u064A]{2,}"
_ADDRESS_TRAILING_CUE_RE = re.compile(
    r"(?:^|(?<=\s))(?:و|(?:و?(?:موبايلي?|هاتفي?|تليفوني?|بريدي?|ايميلي?|إيميلي?|حسابي?|آيباني?|ايباني?|رقمي?|القومي|رقم"
    r"|(?:ال)?(?:دعوى|دعوي|قضية|قضيه|محضر|بلاغ|طعن|استئناف|استيناف))))$",
)
# Folded Arabic allowlist for trailing address segments after embedded-PII splits.
_ADDRESS_TAIL_CUE_RE = re.compile(
    r"(?<!\w)(?:(?:ال)?(?:عماره|برج|شقه|دور|طابق|مبني|قطعه|عقار|بلوك|منزل|فيلا"
    r"|شارع|طريق|ميدان|حي|قريه|محافظه|مدينه|مركز|قسم|مجمع|كمبوند|تجمع)"
    r"|ش\.|بجوار|امام|خلف|ناصيه|رقم\s+\d+"
    r"|القاهره|الجيزه|الاسكندريه|الدقي|المعادي|مصر\s+الجديده|مدينه\s+نصر"
    r"|المهندسين|الزمالك|الشيخ\s+زايد|اكتوبر|العبور|شبرا|حلوان|طنطا|المنصوره"
    r"|الشرقيه|المنوفيه|القليوبيه|البحيره|الغربيه|الفيوم|اسيوط|المنيا|سوهاج"
    r"|قنا|الاقصر|اسوان|بورسعيد|السويس|الاسماعيليه|دمياط|كفر\s+الشيخ"
    r"|بني\s+سويف|مطروح|البحر\s+الاحمر|سيناء|الشروق|الرحاب|مدينتي|الهرم"
    r"|فيصل|العجوزه|المنيل|عين\s+شمس|المرج|المقطم|العباسيه|امبابه|المحله"
    r"|الزقازيق|بنها|دمنهور)(?!\w)|(?<!\w)ش(?=\d)"
)

_HONORIFIC_PERSON_RE = re.compile(
    r"(?<!\w)"
    r"(?:السيد|السيدة|الأستاذ|الأستاذة|الاستاذ|الاستاذة|أ\.|Mr\.?|Mrs\.?|Ms\.?|Dr\.?)"
    r"(?:\s*/\s*|\s*:\s*|\s+)"
    rf"(?P<name>{_WORD_TOKEN}(?:\s+{_WORD_TOKEN}){{0,3}})"
)

_ROLE_PERSON_RE = re.compile(
    r"(?<!\w)"
    r"(?:اسم\s+الموكل|الموكل|المدعى\s+عليه|المدعي\s+عليه"
    r"|المدعي\s+بالحق\s+المدني|المدعي|المتهم|الشاهد|المحامي)"
    r"(?:\s*/\s*|\s*:\s*|\s+)"
    rf"(?P<name>{_WORD_TOKEN}(?:\s+{_WORD_TOKEN}){{0,3}})"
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
        "شركه",
        "مؤسسة",
        "مؤسسه",
        "هيئة",
        "هيئه",
        "بنك",
        "جهة",
        "جهه",
        "وزارة",
        "وزاره",
        "محكمة",
        "محكمه",
        "نيابة",
        "نيابه",
        "مكتب",
        "نقابة",
        "جمعية",
        "دعوى",
        "الدعوى",
        "الدعوي",
        "دعواي",
        "قضية",
        "قضيه",
        "القضية",
        "القضيه",
        "قضيتي",
        "المحضر",
        "محضري",
        "حسابي",
        "ايبان",
        "آيبان",
        "الايبان",
        "الآيبان",
        "الشكوى",
        "الشكوي",
        "شكواي",
        "الطعن",
        "طعني",
        "الاستئناف",
        "الاستيناف",
        "الملف",
        "ملفي",
        "جنحة",
        "جناية",
        "هرب",
        "أحال",
        "احال",
        "رفض",
        "يطلب",
        "يطالب",
        "ادعى",
        "تقدم",
        "استأنف",
        "استانف",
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
        "هو",
        "هي",
        "هم",
        "هذا",
        "هذه",
        "ذلك",
        "تلك",
        "كان",
        "كانت",
    }
)


class _IntervalIndex:
    """O(log k) overlap queries over merged half-open ``[start, end)`` spans."""

    def __init__(self, spans: list[Span]) -> None:
        merged: list[tuple[int, int]] = []
        for s in sorted(spans, key=lambda item: (item.start, item.end)):
            if merged and s.start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], s.end))
            else:
                merged.append((s.start, s.end))
        self._starts = [iv[0] for iv in merged]
        self._ends = [iv[1] for iv in merged]

    def overlaps(self, start: int, end: int) -> bool:
        idx = bisect.bisect_left(self._starts, end)
        if idx > 0 and self._ends[idx - 1] > start:
            return True
        return False

    def overlapping(self, start: int, end: int) -> list[tuple[int, int]]:
        idx = bisect.bisect_right(self._ends, start)
        found: list[tuple[int, int]] = []
        while idx < len(self._starts) and self._starts[idx] < end:
            found.append((max(self._starts[idx], start), min(self._ends[idx], end)))
            idx += 1
        return found


def _is_ascii_alnum(ch: str) -> bool:
    return ("0" <= ch <= "9") or ("A" <= ch <= "Z") or ("a" <= ch <= "z")


def _iban_mod97(compact: str) -> int:
    """ISO-13616 MOD-97 check (valid IBANs yield remainder 1)."""
    rearranged = compact[4:] + compact[:4]
    remainder = 0
    for ch in rearranged:
        if "0" <= ch <= "9":
            remainder = (remainder * 10 + (ord(ch) - 48)) % 97
        else:
            val = ord(ch) - 55  # 'A' -> 10 .. 'Z' -> 35
            remainder = (remainder * 100 + val) % 97
    return remainder


def _has_iban_cue_before(norm: str, start: int) -> bool:
    raw_before = norm[max(0, start - 35) : start]
    seg_before = re.split(r"[\n.،؛!?؟]", raw_before)[-1]
    cue_before = _fold_arabic(seg_before).rstrip(
        " \t\u00a0:\u200b\u200c\u200d\u200e\u200f\u061c\ufeff"
    )
    return _IBAN_CUE_RE.search(cue_before) is not None


def _find_intl_ibans(norm: str, text: str, eg_index: _IntervalIndex) -> list[Span]:
    """Find ISO-13616 non-Egyptian IBANs with exact country length + MOD-97."""
    found: list[Span] = []
    n = len(norm)
    last_end = 0
    for m in _INTL_IBAN_PREFIX_RE.finditer(norm):
        if m.start() < last_end:
            continue
        cc = m.group(1).upper()
        target_len = _ISO_IBAN_LENGTHS.get(cc)
        if target_len is None:
            continue
        chars = [cc, m.group(2), m.group(3)]
        pos = m.end()
        needed = target_len - 4
        ok = True
        for _ in range(needed):
            sep_count = 0
            while pos < n and sep_count < 3 and norm[pos] in _IBAN_SEP_CHARS:
                pos += 1
                sep_count += 1
            if pos >= n or not _is_ascii_alnum(norm[pos]):
                ok = False
                break
            chars.append(norm[pos].upper())
            pos += 1
        if not ok:
            continue
        if pos < n and _is_ascii_alnum(norm[pos]):
            continue
        if eg_index.overlaps(m.start(), pos):
            continue
        compact = "".join(chars)
        if _iban_mod97(compact) != 1 and not _has_iban_cue_before(norm, m.start()):
            continue
        found.append(
            Span(
                entity_type=EntityType.IBAN,
                start=m.start(),
                end=pos,
                text=text[m.start() : pos],
            )
        )
        last_end = pos
    return found


def _fold_arabic(text: str) -> str:
    return _ARABIC_MARKS_RE.sub("", text).translate(_ARABIC_FOLD_TABLE)


def _is_judicial_year(folded_span: str) -> bool:
    """O(1) check for judicial-year suffixes ('ق', 'قضائيه', 'القضائيه')."""
    for suffix in ("القضائيه", "قضائيه", "ق"):
        if folded_span.endswith(suffix):
            head = folded_span[: -len(suffix)]
            if head and (head[-1].isdigit() or head[-1] in _HSEP_CHARS):
                return True
    return False


def _strip_cue_tail(before_clause: str) -> str:
    return before_clause.rstrip(_HSEP_STRIP + ":([")


def _before_case_clause(norm: str, start: int, window: int = 400) -> str:
    """Return the Arabic-folded clause before ``start``, preserving headings
    across comma-separated 2+ citation lists while stopping at hard breaks."""
    before_window = norm[max(0, start - window) : start]
    if "\n" in before_window:
        # Keep form headings like "رقم الدعوى:\n2345 لسنة 2025" attached.
        before_window = re.sub(r"([:/])[ \t]*\r?\n[ \t]*", r"\1 ", before_window)
        # Also join a single newline after a direct cue without ":" or "/"
        # (e.g. "رقم الدعوى\n2345 لسنة 2025" or CRLF/bidi-terminated headings).
        stripped_bw = before_window.rstrip(_HSEP_STRIP)
        if stripped_bw.endswith("\n"):
            prev_line, _sep, prev_tail = stripped_bw[:-1].rpartition("\n")
            prev_cue = _fold_arabic(
                _strip_cue_tail(prev_tail.rstrip("\r" + _HSEP_STRIP))
            )
            if _DIRECT_CASE_OR_NUM_RE.search(prev_cue):
                before_window = (
                    (prev_line + "\n" if prev_line else "")
                    + prev_tail.rstrip("\r" + _HSEP_STRIP)
                    + " "
                )
    sentence = (
        _HARD_SPLIT_RE.split(before_window)[-1]
        if any(ch in before_window for ch in "\n.؛!?؟")
        else before_window
    )
    if "،" in sentence:
        parts = sentence.split("،")
        kept = parts[-1]
        for idx in range(len(parts) - 2, -1, -1):
            prev = parts[idx]
            next_seg = parts[idx + 1]
            ends_num = bool(re.search(r"(?<!\d)\d{1,7}[ \t\u00a0]*$", prev))
            if (
                _LIST_TAIL_CITATION_RE.search(prev) or ends_num
            ) and _LIST_ITEM_LEAD_RE.match(next_seg):
                kept = prev + "،" + kept
            else:
                break
    else:
        kept = sentence
    if "ن" in kept or "م" in kept or "ق" in kept:
        prev_citations = list(_CASE_NUMBER_YEAR_RE.finditer(kept))
        if prev_citations:
            tail = kept[prev_citations[-1].end() :]
            tail_folded = _fold_arabic(tail)
            keeps_statute_prefix = bool(
                re.match(
                    r"^\s*(?:بشان|في[ \t]+شان|باصدار|بتعديل|بتنظيم|المعدل)",
                    tail_folded,
                )
                and _LAW_CTX_RE.search(_fold_arabic(kept[: prev_citations[-1].start()]))
            )
            if (
                tail
                and not keeps_statute_prefix
                and not _LIST_JOIN_RE.fullmatch(tail_folded)
            ):
                kept = tail
    return _fold_arabic(kept)


def _slash_parts(norm: str, start: int, end: int) -> tuple[int, int] | None:
    parts = [p.strip(_HSEP_STRIP) for p in norm[start:end].split("/")]
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    return int(parts[0]), int(parts[1])


def _is_month_year_slash(norm: str, start: int, end: int) -> bool:
    parsed = _slash_parts(norm, start, end)
    if parsed is None:
        return False
    a, b = parsed
    return (1900 <= a <= 2099 and 1 <= b <= 12) or (1900 <= b <= 2099 and 1 <= a <= 12)


def _is_date_or_year_range_slash(norm: str, start: int, end: int) -> bool:
    parsed = _slash_parts(norm, start, end)
    if parsed is None:
        return False
    a, b = parsed
    if 1900 <= a <= 2099 and 1900 <= b <= 2099:
        return True
    return (1900 <= a <= 2099 and 1 <= b <= 12) or (1900 <= b <= 2099 and 1 <= a <= 12)


def _is_two_digit_slash(norm: str, start: int, end: int) -> bool:
    raw_parts = [p.strip(_HSEP_STRIP) for p in norm[start:end].split("/")]
    return (
        len(raw_parts) == 2
        and raw_parts[0].isdigit()
        and raw_parts[1].isdigit()
        and len(raw_parts[1]) == 2
        and 0 <= int(raw_parts[1]) <= 99
    )


def _is_plausible_day_month_slash(norm: str, start: int, end: int) -> bool:
    if not _is_two_digit_slash(norm, start, end):
        return False
    parsed = _slash_parts(norm, start, end)
    if parsed is None:
        return False
    a, b = parsed
    return (1 <= a <= 31 and 1 <= b <= 12) or (1 <= a <= 12 and 0 <= b <= 99)


def _is_date_cue_blocked_slash(norm: str, start: int, end: int, cue: str) -> bool:
    if not _DATE_CUE_RE.search(cue):
        return False
    if _is_month_year_slash(norm, start, end):
        return True
    if _is_two_digit_slash(norm, start, end):
        if _MONTH_CUE_RE.search(cue):
            parsed = _slash_parts(norm, start, end)
            return parsed is not None and 1 <= parsed[0] <= 12
        return _is_plausible_day_month_slash(norm, start, end)
    return False


def _has_adjacent_slash_date(norm: str, start: int, end: int) -> bool:
    """True when a plausible month/year slash span sits inside DD/MM/YYYY,
    DD/MM/YY, YYYY/MM/DD, or YY/MM/DD (even with whitespace/bidi marks)."""
    parsed = _slash_parts(norm, start, end)
    if parsed is None:
        return False
    a, b = parsed
    # Left side: DD / MM/YYYY or DD / MM/YY
    i = start - 1
    while i >= 0 and norm[i] in _HSEP_CHARS:
        i -= 1
    is_year_b = (1900 <= b <= 2099) or (
        _is_two_digit_slash(norm, start, end) and 0 <= b <= 99
    )
    if i >= 0 and norm[i] == "/" and is_year_b and 1 <= a <= 12:
        i -= 1
        while i >= 0 and norm[i] in _HSEP_CHARS:
            i -= 1
        d_end = i + 1
        while i >= 0 and norm[i].isascii() and norm[i].isdigit():
            i -= 1
        day_str = norm[i + 1 : d_end]
        if day_str and 1 <= int(day_str) <= 31:
            return True
    # Right side: YYYY/MM / DD or YY/MM / DD
    raw_parts = [p.strip(_HSEP_STRIP) for p in norm[start:end].split("/")]
    is_year_a = (1900 <= a <= 2099) or (
        len(raw_parts) == 2
        and raw_parts[0].isdigit()
        and len(raw_parts[0]) == 2
        and 0 <= a <= 99
    )
    j = end
    n = len(norm)
    while j < n and norm[j] in _HSEP_CHARS:
        j += 1
    if j < n and norm[j] == "/" and is_year_a and 1 <= b <= 12:
        j += 1
        while j < n and norm[j] in _HSEP_CHARS:
            j += 1
        d_start = j
        while j < n and norm[j].isascii() and norm[j].isdigit():
            j += 1
        day_str = norm[d_start:j]
        if day_str and 1 <= int(day_str) <= 31:
            return True
    return False


def _has_adjacent_slash_token(norm: str, start: int, end: int) -> bool:
    """True when a 2-part slash match touches ``/<digits>`` on either side
    (ignoring horizontal whitespace/bidi marks), preventing ``1/88/2025`` corruption."""
    i = start - 1
    while i >= 0 and norm[i] in _HSEP_CHARS:
        i -= 1
    if i >= 0 and norm[i] == "/":
        i -= 1
        while i >= 0 and norm[i] in _HSEP_CHARS:
            i -= 1
        if i >= 0 and norm[i].isascii() and norm[i].isdigit():
            return True
    j = end
    n = len(norm)
    while j < n and norm[j] in _HSEP_CHARS:
        j += 1
    if j < n and norm[j] == "/":
        j += 1
        while j < n and norm[j] in _HSEP_CHARS:
            j += 1
        if j < n and norm[j].isascii() and norm[j].isdigit():
            return True
    return False


_GENAH_JENAYAT_RE = re.compile(
    r"(?:ال)?جنح(?:ه)?[ \t]+و(?:ال)?جناي(?:ات|ه)"
    r"|(?:ال)?جناي(?:ات|ه)[ \t]+و(?:ال)?جنح(?:ه)?"
)


def _has_law_without_case_override(
    before_clause: str, after_window: str, *, stored_mode: bool = False
) -> bool:
    law_re = _STATUTORY_LAW_RE if stored_mode else _LAW_CTX_RE
    last_match = None
    for m in law_re.finditer(before_clause):
        last_match = m
    if last_match is None:
        return False
    last_law = last_match.end()
    # "الدعوى المتعلقة بقرار الفصل التعسفي رقم ..." is a dismissal decision,
    # not an executive/statutory decree.
    if (
        not stored_mode
        and last_match.group(0).endswith("قرار")
        and re.match(r"[ \t]+(?:ال)?(?:فصل|احال[ةه])(?!\w)", before_clause[last_law:])
        and _CASE_CTX_RE.search(before_clause[: last_match.start()])
    ):
        return False
    cue = _strip_cue_tail(before_clause)
    if stored_mode:
        between = cue[last_law:].strip()
        if re.search(
            r"(?:^|\s)(?:علي|في|عن|ضد|امام|بخصوص|حول|مع|ل|ب)"
            r"(?:\s+(?:و?ب?رقم|رقمي|ارقام))?$",
            between,
        ):
            return False
        if re.search(
            r"(?:^|\s)(?:لا|لم|لن|ليس|ليست|تم|ايه|هل|ماذا|ينطبق|يطبق|بيطبق|"
            r"يسري|يحكم|يقول|بيقول|ينص|يشمل|يغطي|يخص|يسمح|يمنع|يحدد|"
            r"يعطي|يمنح|يتعلق|رفض|قبول|تاجيل|تطبيق)(?=\s|$)",
            between,
        ):
            return False
        if (
            not re.search(r"(?:^|\s)(?:و?ب?رقم|رقمي|ارقام|و)$", between)
            and len(between.split()) > 4
        ):
            return False
    if stored_mode and _COURT_SUFFIX_RE.match(after_window):
        return False
    m_dir = _DIRECT_OVERRIDE_RE.search(cue)
    if m_dir is not None:
        # Still protect statute titles like "قانون الطعن رقم 57 لسنة 1959",
        # "قانون استئناف الجنايات رقم 1 لسنة 2024", "قانون الجنايات والجنح",
        # and "قانون تنظيم الشكاوى والتظلمات رقم 10 لسنة 2020".
        cue_head = re.sub(r"[ \t]+(?:و?ب?ارقام|و?ب?رقمي|و?ب?رقم)$", "", cue)
        is_statute_title_noun = (
            _STATUTE_TITLE_NOUN_RE.search(m_dir.group(0)) is not None
        )
        if (
            (
                is_statute_title_noun
                and _LAW_TITLE_PREFIX_RE.search(cue[: m_dir.start()])
            )
            or _LAW_TITLE_PREFIX_RE.search(cue_head)
            or _GENAH_JENAYAT_RE.search(before_clause[last_law:])
        ):
            return True
        return False
    if _JUDGMENT_BEFORE_RE.search(cue) and _AFTER_JUDGMENT_COURT_RE.match(after_window):
        return False
    if stored_mode and _DIRECT_CASE_OR_NUM_RE.search(cue):
        if re.search(
            rf"(?<!\w){_PROCLITIC}(?:دعوي|قضيه|محضر|طعن|استئناف)[ \t]+رقم$", cue
        ):
            return False
    for m in _CASE_OVERRIDE_RE.finditer(before_clause):
        if m.start() < last_law:
            continue
        prefix = before_clause[: m.start()]
        if _LAW_TITLE_PREFIX_RE.search(prefix):
            continue
        if _GENAH_JENAYAT_RE.search(before_clause[last_law:]):
            continue
        return False
    return True


def _has_direct_case_or_coord_head(norm: str, start: int, cue: str) -> bool:
    if _DIRECT_CASE_OR_NUM_RE.search(cue):
        return True
    pos = start
    for _ in range(10):
        if (
            pos <= 0
            or norm[pos - 1] not in ("،", "و", "-", ":")
            and norm[pos - 1] not in _HSEP_CHARS
        ):
            return False
        # Check a full preceding citation ("100 لسنة 2024، ") BEFORE bare
        # coordinated leading digits so "2024، " is not mistaken for a number.
        list_start = max(0, pos - 80)
        sep_m = _LIST_PREV_CITATION_RE.search(norm[list_start:pos])
        if sep_m is not None:
            c_start = list_start + sep_m.start()
            head_cue = _strip_cue_tail(_before_case_clause(norm, c_start))
            if _DIRECT_CASE_OR_NUM_RE.search(head_cue):
                return True
            pos = c_start
            continue
        slice_start = max(0, pos - 24)
        coord = _COORD_FIRST_NUM_RE.search(norm[slice_start:pos])
        if coord is not None:
            c_start = slice_start + coord.start(1)
            head_cue = _strip_cue_tail(_before_case_clause(norm, c_start))
            if _DIRECT_CASE_OR_NUM_RE.search(head_cue):
                return True
            pos = c_start
            continue
        return False
    return False


def _is_case_number_context(
    norm: str,
    start: int,
    end: int,
    *,
    require_before_keyword: bool = False,
) -> bool:
    """True when ``norm[start:end]`` sits in a case/report context, not a law."""
    before_clause = _before_case_clause(norm, start)
    cue = _strip_cue_tail(before_clause)
    after_window = _fold_arabic(norm[end : end + 40])
    folded_span = _fold_arabic(norm[start:end])

    if not require_before_keyword and _is_judicial_year(folded_span):
        if _has_law_without_case_override(before_clause, after_window):
            return False
        return True

    last_case_match = None
    for m in _CASE_CTX_RE.finditer(before_clause):
        last_case_match = m
    last_case = last_case_match.end() if last_case_match is not None else -1

    if not require_before_keyword and not _is_judicial_year(folded_span):
        if not (
            _has_direct_case_or_coord_head(norm, start, cue)
            or _COURT_SUFFIX_RE.match(after_window)
        ):
            if last_case < 0:
                return False
            between = cue[last_case:].strip()
            if not between or _TOPIC_YEAR_BETWEEN_RE.match(between) is None:
                return False

    if require_before_keyword:
        if _is_date_cue_blocked_slash(norm, start, end, cue):
            return False
        if not (
            _has_direct_case_or_coord_head(norm, start, cue)
            or _COURT_SUFFIX_RE.match(after_window)
            or _TOPIC_SLASH_CUE_RE.search(cue)
        ):
            return False

    last_law = max((m.end() for m in _LAW_CTX_RE.finditer(before_clause)), default=-1)
    if last_law >= 0:
        return not _has_law_without_case_override(before_clause, after_window)

    if _COURT_SUFFIX_RE.match(after_window):
        return True
    if _DIRECT_OVERRIDE_RE.search(cue):
        return True
    if _JUDGMENT_BEFORE_RE.search(cue) and _AFTER_JUDGMENT_COURT_RE.match(after_window):
        return True
    if last_case >= 0:
        return True
    return False


def is_stored_case_number_allowed(
    text: str,
    start: int,
    end: int,
    *,
    is_slash: bool,
    norm: str | None = None,
) -> bool:
    """Turn-2 context guard for stored ``CASE_NUMBER`` values (SCRUM-529).

    Prevents a stored ``14 لسنة 2025`` from redacting ``قانون العمل رقم 14 لسنة 2025``
    and prevents a stored ``3/2025`` from corrupting ``فصلوني يوم 15 / 3 / 2025``
    or RTL ``2025 / 3 / 15``, without letting impossible months or bare قرار
    bypass redaction.
    """
    folded_norm = norm if norm is not None else to_ascii_digits(text)
    val_norm = folded_norm[start:end].strip(_HSEP_STRIP)
    if val_norm.isdigit():
        cue = _strip_cue_tail(_before_case_clause(folded_norm, start))
        return bool(_DIRECT_CASE_OR_NUM_RE.search(cue))
    if is_slash and (
        _has_adjacent_slash_date(folded_norm, start, end)
        or _has_adjacent_slash_token(folded_norm, start, end)
    ):
        return False
    before_clause = _before_case_clause(folded_norm, start)
    cue = _strip_cue_tail(before_clause)
    after_window = _fold_arabic(folded_norm[end : end + 40])
    if is_slash:
        if _is_date_cue_blocked_slash(folded_norm, start, end, cue):
            return False
        if _is_date_or_year_range_slash(
            folded_norm, start, end
        ) or _is_plausible_day_month_slash(folded_norm, start, end):
            if not (
                _DIRECT_CASE_OR_NUM_RE.search(cue)
                or _COURT_SUFFIX_RE.match(after_window)
            ):
                return False
    if before_clause.isascii():
        return True
    if _has_law_without_case_override(before_clause, after_window, stored_mode=True):
        return False
    return True


def _starts_iban_length_token(norm: str, w_end: int, cc: str) -> bool:
    """True only when an IBAN-length body follows a 2-letter country prefix."""
    is_eg = cc == "EG"
    target_len = 29 if is_eg else _ISO_IBAN_LENGTHS[cc]
    n = len(norm)
    pos = w_end
    count = 0
    while count < target_len - 1:
        sep = 0
        j = pos
        while j < n and sep < 3 and norm[j] in _IBAN_SEP_CHARS:
            j += 1
            sep += 1
        if j >= n:
            break
        ch = norm[j]
        if count < 2:
            if not (ch.isascii() and ch.isdigit()):
                return False
        elif is_eg:
            if not (ch.isascii() and ch.isdigit()):
                break
        elif not _is_ascii_alnum(ch):
            break
        count += 1
        pos = j + 1
    if pos < n and _is_ascii_alnum(norm[pos]):
        return False
    total = 2 + count
    return (27 <= total <= 30) if is_eg else (total == target_len)


def _trim_person_name(
    raw_name: str,
    base_start: int,
    *,
    after_role: bool = False,
    blocked: _IntervalIndex | None = None,
    norm: str | None = None,
) -> tuple[int, int, str] | None:
    """Stop name capture at non-name Arabic stopwords; allow 1+ word after prefix.

    After a legal role (e.g. المدعي / المتهم / المحامي / الشاهد), reject captures
    whose first word starts with «ال» (such as العام / الأول / الوحيد).
    """
    words = list(re.finditer(_WORD_TOKEN, raw_name))
    if not words:
        return None
    if after_role and words[0].group(0).startswith("ال"):
        return None
    kept: list[re.Match[str]] = []
    for idx, w in enumerate(words):
        w_start = base_start + w.start()
        w_end = base_start + w.end()
        if blocked is not None and blocked.overlaps(w_start, w_end):
            break
        tok = w.group(0)
        if norm is not None and len(tok) == 2 and tok.isascii():
            cc = tok.upper()
            if (cc == "EG" or cc in _ISO_IBAN_LENGTHS) and _starts_iban_length_token(
                norm, w_end, cc
            ):
                break
        if (after_role or idx > 0) and (
            tok in _NON_NAME_WORDS
            or _BOUNDARY_CASE_ACCOUNT_RE.match(_fold_arabic(tok)) is not None
        ):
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

        eg_ibans = [
            Span(
                entity_type=EntityType.IBAN,
                start=m.start(),
                end=m.end(),
                text=text[m.start() : m.end()],
            )
            for m in _EG_IBAN_RE.finditer(norm)
        ]
        eg_index = _IntervalIndex(eg_ibans)
        for m in _EG_IBAN_CUED_RE.finditer(norm):
            start, end = m.start(), m.end()
            if eg_index.overlaps(start, end):
                continue
            if _has_iban_cue_before(norm, start):
                eg_ibans.append(
                    Span(
                        entity_type=EntityType.IBAN,
                        start=start,
                        end=end,
                        text=text[start:end],
                    )
                )
        eg_index = _IntervalIndex(eg_ibans)
        intl_ibans = _find_intl_ibans(norm, text, eg_index)
        iban_spans = eg_ibans + intl_ibans
        iban_index = _IntervalIndex(iban_spans)
        spans.extend(iban_spans)

        structured_spans: list[Span] = list(iban_spans)

        for m in _NATIONAL_ID_RE.finditer(norm):
            if iban_index.overlaps(m.start(), m.end()):
                continue
            span = Span(
                entity_type=EntityType.NATIONAL_ID,
                start=m.start(),
                end=m.end(),
                text=text[m.start() : m.end()],
            )
            spans.append(span)
            structured_spans.append(span)

        for m in _PHONE_RE.finditer(norm):
            if iban_index.overlaps(m.start(), m.end()):
                continue
            digits = re.sub(r"\D", "", m.group(0))
            if len(digits) in (10, 11, 12, 13, 14, 15):
                span = Span(
                    entity_type=EntityType.PHONE,
                    start=m.start(),
                    end=m.end(),
                    text=text[m.start() : m.end()],
                )
                spans.append(span)
                structured_spans.append(span)

        for m in _EMAIL_RE.finditer(text):
            span = Span(
                entity_type=EntityType.EMAIL,
                start=m.start(),
                end=m.end(),
                text=text[m.start() : m.end()],
            )
            spans.append(span)
            structured_spans.append(span)

        case_year_spans: list[Span] = []
        for m in _CASE_NUMBER_YEAR_RE.finditer(norm):
            if _is_case_number_context(norm, m.start(), m.end()):
                # Include coordinated leading case numbers sharing the same year
                # as ONE compound span ("100 و 200 لسنة 2024") so bare "100" is
                # never persisted into Turn-2 redaction ("المادة 100").
                prev_end = case_year_spans[-1].end if case_year_spans else 0
                cand_start = m.start()
                while True:
                    slice_start = max(prev_end, cand_start - 20)
                    coord = _COORD_FIRST_NUM_RE.search(norm[slice_start:cand_start])
                    if coord is None:
                        break
                    c_start = slice_start + coord.start(1)
                    if c_start < prev_end:
                        break
                    before_c = _strip_cue_tail(_before_case_clause(norm, c_start))
                    if _DIRECT_CASE_OR_NUM_RE.search(before_c):
                        cand_start = c_start
                        break
                    prev_slice = max(prev_end, c_start - 20)
                    if _COORD_FIRST_NUM_RE.search(norm[prev_slice:c_start]):
                        cand_start = c_start
                        continue
                    break
                span = Span(
                    entity_type=EntityType.CASE_NUMBER,
                    start=cand_start,
                    end=m.end(),
                    text=text[cand_start : m.end()],
                )
                case_year_spans.append(span)
                spans.append(span)
                structured_spans.append(span)

        case_year_index = _IntervalIndex(case_year_spans)
        for m in _CASE_NUMBER_SLASH_RE.finditer(norm):
            start, end = m.start(), m.end()
            if case_year_index.overlaps(start, end) or iban_index.overlaps(start, end):
                continue
            if _has_adjacent_slash_date(norm, start, end):
                continue
            if _is_case_number_context(norm, start, end, require_before_keyword=True):
                span = Span(
                    entity_type=EntityType.CASE_NUMBER,
                    start=start,
                    end=end,
                    text=text[start:end],
                )
                spans.append(span)
                structured_spans.append(span)

        structured_index = _IntervalIndex(structured_spans)

        for m in _ADDRESS_RE.finditer(norm):
            raw = m.group(0).rstrip()
            end = m.start() + len(raw)
            if end < len(norm) and norm[end].isalnum():
                snap = end
                while snap < len(norm) and snap - end < 15 and norm[snap].isalnum():
                    snap += 1
                num_tail = re.match(r"[ \t]+\d{1,4}(?!\d)", norm[snap:])
                if num_tail is not None:
                    snap += num_tail.end()
                raw = norm[m.start() : snap].rstrip()
                end = m.start() + len(raw)
            overlaps = structured_index.overlapping(m.start(), end)
            if not overlaps:
                body = _ADDRESS_PREFIX_RE.sub("", raw).strip()
                if len(body) >= 3 or (body and any(ch.isdigit() for ch in body)):
                    spans.append(
                        Span(
                            entity_type=EntityType.ADDRESS,
                            start=m.start(),
                            end=end,
                            text=text[m.start() : end],
                        )
                    )
                continue
            cursor = m.start()
            segments: list[tuple[int, int]] = []
            for ov_start, ov_end in overlaps:
                if ov_start > cursor:
                    segments.append((cursor, ov_start))
                cursor = max(cursor, ov_end)
            if cursor < end:
                segments.append((cursor, end))
            for seg_start, seg_end in segments:
                seg_text = norm[seg_start:seg_end]
                trimmed = seg_text.rstrip(" \t\u00a0،؛:.-")
                if seg_end < end:
                    while True:
                        stripped = _ADDRESS_TRAILING_CUE_RE.sub("", trimmed).rstrip(
                            " \t\u00a0،؛:.-"
                        )
                        if stripped == trimmed:
                            break
                        trimmed = stripped
                if seg_start == m.start():
                    seg_end = seg_start + len(trimmed)
                    body = _ADDRESS_PREFIX_RE.sub("", trimmed).strip()
                    if len(body) >= 3 or (body and any(ch.isdigit() for ch in body)):
                        spans.append(
                            Span(
                                entity_type=EntityType.ADDRESS,
                                start=seg_start,
                                end=seg_end,
                                text=text[seg_start:seg_end],
                            )
                        )
                else:
                    left_len = len(trimmed) - len(trimmed.lstrip(" \t\u00a0،؛:.-"))
                    seg_start += left_len
                    final_text = trimmed[left_len:]
                    seg_end = seg_start + len(final_text)
                    if len(final_text) >= 2:
                        has_tail_cue = bool(
                            _ADDRESS_TAIL_CUE_RE.search(_fold_arabic(final_text))
                        )
                        spans.append(
                            Span(
                                entity_type=EntityType.ADDRESS,
                                start=seg_start,
                                end=seg_end,
                                text=text[seg_start:seg_end],
                                store_value=has_tail_cue,
                            )
                        )

        person_spans: list[Span] = []
        for pattern, after_role in (
            (_ROLE_PERSON_RE, True),
            (_HONORIFIC_PERSON_RE, False),
        ):
            for m in pattern.finditer(text):
                if not after_role and any(
                    s.start <= m.start() < s.end for s in person_spans
                ):
                    continue
                trimmed = _trim_person_name(
                    m.group("name"),
                    m.start("name"),
                    after_role=after_role,
                    blocked=iban_index,
                    norm=norm,
                )
                if trimmed is not None:
                    start, end, val = trimmed
                    span = Span(
                        entity_type=EntityType.PERSON,
                        start=start,
                        end=end,
                        text=val,
                    )
                    person_spans.append(span)
                    spans.append(span)

        return spans
