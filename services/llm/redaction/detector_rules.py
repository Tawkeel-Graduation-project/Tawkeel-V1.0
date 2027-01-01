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
from services.llm.redaction.normalize import (
    INVIS_BIDI_CHARS,
    build_mid_court_opt,
    is_valid_mid_court,
    to_ascii_digits,
)

# Horizontal whitespace, NBSP, ASCII/Unicode dashes, and invisible/bidi marks
# commonly inserted around IBANs by RTL editors and bank apps.
_IBAN_INVIS_RAW = (
    "\u200b\u200c\u200d\u200e\u200f\u061c\ufeff"
    "\u202a\u202b\u202c\u202d\u202e\u2060\u2066\u2067\u2068\u2069"
)
_IBAN_INVIS_OPT = rf"[{INVIS_BIDI_CHARS}]*"
_IBAN_SEP_CHARS = frozenset(
    " \t\u00a0.-\u2010\u2011\u2012\u2013\u2014" + _IBAN_INVIS_RAW
)
_IBAN_HSEP = rf"[ \t\u00a0\u2010-\u2014{INVIS_BIDI_CHARS}.\-]"
_IBAN_SEP = rf"{_IBAN_HSEP}{{0,3}}(?:(?:\r?\n|(?:\\r)?\\n){_IBAN_HSEP}{{0,3}})?"

# Egyptian IBAN (EG + 27 digits, no MOD-97 requirement so check-digit typos and
# synthetic test numbers are still redacted fail-closed). Allow adjoining letters
# (e.g. IBANEG..., ...EGP) while still rejecting adjoining digits.
_EG_IBAN_RE = re.compile(
    rf"(?<![0-9])[Ee]{_IBAN_SEP}[Gg](?:{_IBAN_SEP}\d){{27}}(?![0-9])"
)
# Mistyped Egyptian IBAN (missing/extra digit): unbroken 25-28 digit runs
# (allowing invisible marks inside) require NO cue, bank-grouped 4-digit runs
# (25, 26, or 28 digits) require NO cue (trimming a trailing 2-digit amount when
# followed by a currency word), and arbitrary spaced runs require an explicit cue.
_EG_IBAN_INV = r"[\u200b-\u200f\u061c\ufeff]{0,3}"
_EG_IBAN_UNBROKEN_RE = re.compile(
    rf"(?<![0-9])[Ee]{_IBAN_SEP}[Gg]{_IBAN_SEP}"
    rf"\d(?:{_EG_IBAN_INV}\d){{24,27}}(?![0-9])"
)
_EG_IBAN_GROUPED_RE = re.compile(
    rf"(?<![0-9])[Ee]{_IBAN_SEP}[Gg]{_IBAN_SEP}"
    rf"\d{{2}}(?:{_IBAN_SEP}\d{{4}}){{5}}"
    rf"(?:{_IBAN_SEP}\d{{4}}(?P<extra2>{_IBAN_SEP}\d{{2}})?|{_IBAN_SEP}\d{{3}})(?![0-9])"
)
_EG_CURRENCY_AFTER_RE = re.compile(
    r"^[ \t\u00a0\r\n]*(?:جنيها|جنيهات|جنيه|ج\.م|مصري|قروش|قرش"
    r"|دولار|ريال|يورو|الف|ألف|مليون|EGP|USD|EUR|GBP|SAR|AED|L\.E\.|LE)(?!\w)",
    re.I,
)
_EG_BANK_GROUP_TRIM_RE = re.compile(
    rf"^(?P<base>[Ee]{_IBAN_SEP}[Gg]{_IBAN_SEP}\d{{2}}"
    rf"(?:{_IBAN_SEP}\d{{4}}){{5}}"
    rf"(?:{_IBAN_SEP}\d{{4}}|{_IBAN_SEP}\d{{3}}))"
    rf"{_IBAN_SEP}\d{{1,2}}$"
)
_EG_IBAN_CUED_RE = re.compile(
    rf"(?<![0-9])[Ee]{_IBAN_SEP}[Gg](?:{_IBAN_SEP}\d){{25,28}}(?![0-9])"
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

_INTL_IBAN_GAP = rf"[{INVIS_BIDI_CHARS} \t\u00a0\-]{{0,3}}"
_INTL_IBAN_PREFIX_RE = re.compile(
    rf"([A-Za-z]{{2}}){_INTL_IBAN_GAP}(\d){_IBAN_INVIS_OPT}(\d)"
)
_ISO_CURRENCY_SUFFIXES = frozenset(
    {
        "AED",
        "AFN",
        "ALL",
        "AMD",
        "ANG",
        "AOA",
        "ARS",
        "AUD",
        "AWG",
        "AZN",
        "BAM",
        "BBD",
        "BDT",
        "BGN",
        "BHD",
        "BIF",
        "BMD",
        "BND",
        "BOB",
        "BRL",
        "BSD",
        "BTN",
        "BWP",
        "BYN",
        "BZD",
        "CAD",
        "CDF",
        "CHF",
        "CLP",
        "CNY",
        "COP",
        "CRC",
        "CUP",
        "CVE",
        "CZK",
        "DJF",
        "DKK",
        "DOP",
        "DZD",
        "EGP",
        "ERN",
        "ETB",
        "EUR",
        "FJD",
        "FKP",
        "GBP",
        "GEL",
        "GHS",
        "GIP",
        "GMD",
        "GNF",
        "GTQ",
        "GYD",
        "HKD",
        "HNL",
        "HRK",
        "HTG",
        "HUF",
        "IDR",
        "ILS",
        "INR",
        "IQD",
        "IRR",
        "ISK",
        "JMD",
        "JOD",
        "JPY",
        "KES",
        "KGS",
        "KHR",
        "KMF",
        "KPW",
        "KRW",
        "KWD",
        "KYD",
        "KZT",
        "LAK",
        "LBP",
        "LKR",
        "LRD",
        "LSL",
        "LYD",
        "MAD",
        "MDL",
        "MGA",
        "MKD",
        "MMK",
        "MNT",
        "MOP",
        "MRU",
        "MUR",
        "MVR",
        "MWK",
        "MXN",
        "MYR",
        "MZN",
        "NAD",
        "NGN",
        "NIO",
        "NOK",
        "NPR",
        "NZD",
        "OMR",
        "PAB",
        "PEN",
        "PGK",
        "PHP",
        "PKR",
        "PLN",
        "PYG",
        "QAR",
        "RON",
        "RSD",
        "RUB",
        "RWF",
        "SAR",
        "SBD",
        "SCR",
        "SDG",
        "SEK",
        "SGD",
        "SHP",
        "SLE",
        "SLL",
        "SOS",
        "SRD",
        "SSP",
        "STN",
        "SYP",
        "SZL",
        "THB",
        "TJS",
        "TMT",
        "TND",
        "TOP",
        "TRY",
        "TTD",
        "TWD",
        "TZS",
        "UAH",
        "UGX",
        "USD",
        "UYU",
        "UZS",
        "VES",
        "VND",
        "VUV",
        "WST",
        "XAF",
        "XCD",
        "XOF",
        "XPF",
        "YER",
        "ZAR",
        "ZMW",
        "ZWL",
    }
)

# Egyptian lawsuit / police-report case numbers (SCRUM-529):
_HSEP_CHARS = frozenset(
    " \t\u00a0\u200b\u200c\u200d\u200e\u200f\u061c\ufeff"
    "\u202a\u202b\u202c\u202d\u202e\u2060\u2066\u2067\u2068\u2069"
)
_HSEP_STRIP = "".join(_HSEP_CHARS)
_HSEP_CAP = rf"[ \t\u00a0{INVIS_BIDI_CHARS}]{{1,16}}"
_HSEP_OPT_CAP = rf"[ \t\u00a0{INVIS_BIDI_CHARS}]{{0,16}}"
# Single internal line break allowed (never crosses a blank line \n\n).
_CASE_SEP_OPT = rf"{_HSEP_OPT_CAP}(?:\r?\n{_HSEP_OPT_CAP})?"
_ARABIC_MARK_OPT = rf"[\u064b-\u065f\u0670\u0640{INVIS_BIDI_CHARS}]*"
_CASE_NUM_CORE = (
    rf"(?:\({_HSEP_OPT_CAP}\d{{1,7}}{_HSEP_OPT_CAP}\)"
    rf"|\[{_HSEP_OPT_CAP}\d{{1,7}}{_HSEP_OPT_CAP}\]"
    rf"|\d{{1,7}})"
)
_CASE_YR_4_OR_2 = (
    rf"(?:\({_HSEP_OPT_CAP}(?:(?:19|20)\d{{2}}|\d{{2}}){_HSEP_OPT_CAP}\)"
    rf"|\[{_HSEP_OPT_CAP}(?:(?:19|20)\d{{2}}|\d{{2}}){_HSEP_OPT_CAP}\]"
    rf"|(?:19|20)\d{{2}}|\d{{2}})"
)
_CASE_YR_4 = (
    rf"(?:\({_HSEP_OPT_CAP}(?:19|20)\d{{2}}{_HSEP_OPT_CAP}\)"
    rf"|\[{_HSEP_OPT_CAP}(?:19|20)\d{{2}}{_HSEP_OPT_CAP}\]"
    rf"|(?:19|20)\d{{2}})"
)
_MID_COURT_OPT = build_mid_court_opt(
    _HSEP_CAP, _ARABIC_MARK_OPT, named_group="mid_court"
)
_MID_COURT_ANON_OPT = build_mid_court_opt(_HSEP_CAP, _ARABIC_MARK_OPT)

# Form A: "<digits>[/<digits>] [mid-court] [ل]سنة <1-3d> ق|قضائية" (checked FIRST)
# or "<digits>[/<digits>] [mid-court] [ل]سنة/عام <2 or 4-digit year>".
_CASE_NUMBER_YEAR_RE = re.compile(
    rf"(?<![\d/]){_CASE_NUM_CORE}(?:{_HSEP_OPT_CAP}/{_HSEP_OPT_CAP}\d{{1,7}})?"
    rf"{_MID_COURT_OPT}{_CASE_SEP_OPT}"
    rf"(?:(?:ل{_ARABIC_MARK_OPT})?س{_ARABIC_MARK_OPT}ن{_ARABIC_MARK_OPT}[ةه]"
    rf"{_ARABIC_MARK_OPT}{_CASE_SEP_OPT}\d{{1,3}}{_HSEP_OPT_CAP}"
    rf"(?:ق|(?:ال)?ق{_ARABIC_MARK_OPT}ض{_ARABIC_MARK_OPT}ا{_ARABIC_MARK_OPT}"
    rf"ئ{_ARABIC_MARK_OPT}ي{_ARABIC_MARK_OPT}[ةه])(?!\w)"
    rf"|(?:ل{_ARABIC_MARK_OPT})?(?:س{_ARABIC_MARK_OPT}ن{_ARABIC_MARK_OPT}[ةه]"
    rf"|ع{_ARABIC_MARK_OPT}ا{_ARABIC_MARK_OPT}م){_ARABIC_MARK_OPT}"
    rf"{_CASE_SEP_OPT}{_CASE_YR_4_OR_2}(?!\d))"
)
# Form D: "<digits>/ق/<YYYY>" (judicial) or English "<digits> of <YYYY>".
_CASE_NUMBER_Q_SLASH_RE = re.compile(
    rf"(?<![\d/]){_CASE_NUM_CORE}{_HSEP_OPT_CAP}/{_HSEP_OPT_CAP}"
    rf"ق{_ARABIC_MARK_OPT}{_HSEP_OPT_CAP}/{_HSEP_OPT_CAP}{_CASE_YR_4}(?!\d)"
)
_CASE_NUMBER_OF_RE = re.compile(
    rf"(?<![\d/]){_CASE_NUM_CORE}[ \t]+of[ \t]+{_CASE_YR_4}(?!\d)",
    re.I,
)
_COORD_FIRST_NUM_RE = re.compile(
    rf"(?<![\d/\-])(\d{{1,7}}(?:{_HSEP_OPT_CAP}[/\-\u2013]{_HSEP_OPT_CAP}\d{{1,7}})?)"
    rf"{_MID_COURT_ANON_OPT}{_HSEP_OPT_CAP}(?:،{_HSEP_OPT_CAP}و|و|،){_HSEP_OPT_CAP}$"
)
# Form B: "<digits>[/<digits>]/<year>" or RTL "<year>/<digits>" with case context.
_CASE_NUMBER_SLASH_RE = re.compile(
    rf"(?<![\d/\-\u2013])"
    rf"(?:{_CASE_NUM_CORE}(?:{_HSEP_OPT_CAP}[/\-\u2013]{_HSEP_OPT_CAP}\d{{1,7}})?"
    rf"{_CASE_SEP_OPT}/{_CASE_SEP_OPT}(?:19|20)\d{{2}}"
    rf"|{_CASE_NUM_CORE}(?:{_HSEP_OPT_CAP}[/\-\u2013]{_HSEP_OPT_CAP}\d{{1,7}})?"
    rf"{_CASE_SEP_OPT}/{_CASE_SEP_OPT}\d{{2}}"
    rf"|(?:19|20)\d{{2}}{_CASE_SEP_OPT}/{_CASE_SEP_OPT}\d{{1,7}})"
    rf"(?!\d)(?!{_HSEP_OPT_CAP}/\d)"
)
# Form C: "<digits>[-–\]<year>" or RTL "<year>[-–\]<digits>" after explicit case cue.
_CASE_NUMBER_ALT_SEP_RE = re.compile(
    rf"(?<![\d/\-\u2013\\])"
    rf"(?:{_CASE_NUM_CORE}(?:{_HSEP_OPT_CAP}[/\-\u2013]{_HSEP_OPT_CAP}\d{{1,7}})?"
    rf"{_CASE_SEP_OPT}(?:[\-\u2013]|\\{{1,2}}){_CASE_SEP_OPT}(?:19|20)\d{{2}}"
    rf"|{_CASE_NUM_CORE}(?:{_HSEP_OPT_CAP}[/\-\u2013]{_HSEP_OPT_CAP}\d{{1,7}})?"
    rf"{_CASE_SEP_OPT}(?:[\-\u2013]|\\{{1,2}}){_CASE_SEP_OPT}\d{{2}}"
    rf"|(?:19|20)\d{{2}}{_CASE_SEP_OPT}(?:[\-\u2013]|\\{{1,2}}){_CASE_SEP_OPT}\d{{1,7}})"
    rf"(?!\d)(?!{_HSEP_OPT_CAP}[\-\u2013\\]\d)"
)
_ALT_SEP_CHARS = frozenset("/-\u2013\\")
_ALT_SEP_SPLIT_RE = re.compile(r"[/\-\u2013]|\\+")
_DATE_CUE_RE = re.compile(r"(?:^|\W)(?:ب?تاريخ|يوم|ل?شهر)$")
_MONTH_CUE_RE = re.compile(r"(?:^|\W)ل?شهر$")
_COURT_SUFFIX_WORDS = (
    r"(?:عمال|عمالي|عماليه|مدني|جنح|اداري|جنايات|اسره|تجاري|مستانف"
    r"|جزئي|جزئيه|كلي|كليه|اقتصادي|اقتصاديه|نقض|احوال|تنفيذ|شرعي|اموال)"
)
_LIST_JOIN_RE = re.compile(
    rf"^(?:[ \t\u00a0]+(?:ق|(?:ال)?قضائيه|{_COURT_SUFFIX_WORDS}))?"
    r"[\s\u00a0،و\-]+(?:و?ب?رقم[\s\u00a0:]*)?$"
)
_LIST_ITEM_LEAD_RE = re.compile(r"^[\s\u00a0و\-]*(?:و?ب?رقم[\s\u00a0:]*)?(?:\d|$)")
_LIST_JUD_OPT = r"(?:[ \t\u00a0]+(?:ق|(?:ال)?قضائي[ةه]))?"
_LIST_TAIL_CITATION_RE = re.compile(
    rf"(?:{_CASE_NUMBER_YEAR_RE.pattern}|{_CASE_NUMBER_SLASH_RE.pattern})"
    rf"{_LIST_JUD_OPT}[ \t\u00a0]*$"
)
_LIST_PREV_CITATION_RE = re.compile(
    rf"(?:{_CASE_NUMBER_YEAR_RE.pattern}|{_CASE_NUMBER_SLASH_RE.pattern})"
    rf"{_LIST_JUD_OPT}[ \t\u00a0]*[،و\-][ \t\u00a0،و\-]*(?:و?ب?رقم[\s\u00a0:]*)?$"
)

# Do NOT include ":" so form headers like "رقم الدعوى: ٢٣٤٥ لسنة ٢٠٢٥" keep context.
_HARD_SPLIT_RE = re.compile(r"[\n.؛!?؟]")
_ARABIC_FOLD_TABLE = str.maketrans(
    {"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي"}
)
_ARABIC_MARKS_RE = re.compile(
    r"[\u064b-\u065f\u0670\u0640\u200b-\u200f\u061c\ufeff\u202a-\u202e\u2060\u2066-\u2069]"
)
_PROCLITIC = r"(?:[وف]?(?:[بلك]?ال|لل|[بلك])?)"
_IBAN_CUE_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}"
    r"(?:ايبان|iban|حساب(?:ي|ه|ها|نا)?(?:\s+بنكي|\s+البنكي|\s+رقم)?"
    r"|رقم\s+(?:ال)?(?:ايبان|iban|حساب))(?:\s+رقم)?$",
    re.I,
)
_IBAN_CLAUSE_CUE_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}"
    rf"(?:ايبان(?:ي|ه|ها|نا)?|iban|حساب(?:ي|ه|ها|نا)(?!\w)"
    rf"|حساب[\s{INVIS_BIDI_CHARS}]*(?:ال)?بنكي)(?!\w)",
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
    r"|قرار(?:ين|ات)?\s+(?:ال)?(?:وزير|رئيس|جمهور|مجلس|محافظ|وزراء"
    r"|هيئه(?!\s+(?:ال)?تحقيق(?!\w))|جهه"
    r"|وزاري[ه]?|جمهوري[ه]?|رئاسي[ه]?|تنفيذي[ه]?|تنظيمي[ه]?|اداري[ه]?|تشريعي[ه]?)"
    r"|قرار(?:ين|ات)?(?=\s+(?:رقم|رقمي|ارقام)(?!\w)))(?!\w)"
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
_NUM_WORD = r"(?:و?ب?(?:ارقام(?:ها|هم)?|رقمي|رقم(?:ها|ه|هم)?))"
_COPULA_OPT = r"(?:[ \t]+(?:هو|هي|هم))?"
_NUM_TAIL = rf"(?:[ \t]+{_NUM_WORD})?{_COPULA_OPT}"
_PROS_ADJ = r"(?:[ \t]+(?:العام[ةه]|الاداري[ةه]|الكلي[ةه]|الجزئي[ةه]|العسكري[ةه]))?"
_DIRECT_OVERRIDE_RE = re.compile(
    rf"(?<!\w)(?:"
    rf"(?:في|عن|علي|بخصوص|امام|ضد)[ \t]+{_PROCLITIC}{_CASE_NOUNS}"
    rf"(?:[ \t]+بتاع(?:تي|ت[يه]|ي|ه|ها|نا))?"
    rf"|{_PROCLITIC}{_CASE_NOUNS}(?:[ \t]+بتاع(?:تي|ت[يه]|ي|ه|ها|نا))?"
    rf"|{_PROCLITIC}قرار[ \t]+الطعن"
    rf"|{_PROCLITIC}حكم(?:[ \t]+الصادر)?"
    rf"|{_PROCLITIC}قرار[ \t]+النياب[ةه]{_PROS_ADJ}"
    rf"){_NUM_TAIL}$"
)
_DIRECT_CASE_OR_NUM_RE = re.compile(
    rf"(?<!\w)(?:"
    rf"{_PROCLITIC}{_CASE_NOUNS}(?:[ \t]+بتاع(?:تي|ت[يه]|ي|ه|ها|نا))?{_NUM_TAIL}"
    rf"|{_PROCLITIC}حكم(?:[ \t]+الصادر)?[ \t]+{_NUM_WORD}{_COPULA_OPT}"
    rf"|{_NUM_WORD}{_COPULA_OPT}"
    rf")$"
)
_EXPLICIT_NUM_CUE_RE = re.compile(rf"(?<!\w){_NUM_WORD}{_COPULA_OPT}$")
_ARTICLE_CLAUSE_CUE_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}"
    r"(?:ماده|مادتين|مواد|بند|بندين|بنود|فقره|فقرتين|فقرات|نص|نصوص)"
    r"(?:[ \t]+(?:و?ب?)?رقم)?$"
)
_LATIN_LAW_NUM_RE = re.compile(
    r"(?:(?<!\w)(?:law|laws|act|acts|decree|decrees|statute|statutes"
    r"|regulation|regulations|ordinance)\s+(?:no\.?|number|#)\s*$"
    r"|(?<!\w)(?:civil|labour|labor|penal)\s+code(?:\s+(?:no\.?|number|#))?\s*$"
    r'|"(?:law|statute|decree|act|legislation)'
    r'(?:_(?:no|num|number))?"\s*:\s*"$)',
    re.I,
)
_LATIN_LAW_TITLECASE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:Law|Act|Decree|Statute|Regulation|Ordinance)\s*$"
)
_LATIN_LAW_BLOCK_BEFORE_RE = re.compile(
    r"\b(?:my|our|their|his|her|its|the|a|an|this|that|case|lawsuit|suit|"
    r"claim|complaint|petition|per|under)\s+$",
    re.I,
)
_LATIN_LAW_TIGHT_RE = _LATIN_LAW_NUM_RE
_LATIN_CASE_OVERRIDE_RE = re.compile(
    r"(?<!\w)(?:case|lawsuit|suit|claim|appeal|complaint|report"
    r"|docket|file|matter|petition)(?:_(?:no|num|number|id)|\s+(?:no\.?|number|#))?"
    r"(?:\s+(?:is|was))?(?!\w)[\s:=#\"'(\-]*$",
    re.I,
)
_BETWEEN_DISQUALIFY_RE = re.compile(
    r"(?:^|\s)(?:(?:و|ف|لكن|حيث|ان|انه|انها|هل|ايه|ماذا|متي|كم|بكام|ازاي)(?!\w)"
    r"|[وف]?[بلك]?(?:ال)?(?:ماده|مادتين|مواد|بند|بنود|فقره|فقرات"
    r"|قانون|قرار|لائحه|لايحه|مرسوم"
    r"|مرتب|راتب|اجر|مبلغ|تعويض|ضريب|ايجار|نفقه|غرام"
    r"|ارباح|حوافز|مكاف|دين|قرض|فاتور|شيك|ايصال|ميزاني|جنيه|دولار"
    r"|الف|مليون|نسب|معدل|عدد|مده|فتره|شهر|يوم|اسبوع|كان|كانت|صار"
    r"|اصبح|يساوي|بقيم|قدر|تقدر|وصل|بلغ|حوالي|نحو|قرابه"
    r"|معاش|مستحقات|بدل|رصيد|ساعات|عمول|سلف|رسوم|اتعاب|كفال|مصاريف|موخر))"
)
_LSANA_4DIGIT_RE = re.compile(r"لسنه\s*(?:19|20)\d{2}$")
_DURATION_AFTER_RE = re.compile(
    r"^\s*(?:يوم|يوما|ايام|شهر|شهرا|شهور|اشهر|اسبوع|اسابيع"
    r"|ساعه|ساعات|دقيقه|دقائق|عام|اعوام|سنه|سنوات|سنين)(?!\w)"
)
_AFTER_JUDGMENT_COURT_RE = re.compile(r"^\s*من\s+محكم[ةه](?!\w)")
_JUDGMENT_BEFORE_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}حكم(?:[ \t]+الصادر)?[ \t]+{_NUM_WORD}{_COPULA_OPT}$"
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
_TWO_DIGIT_YEAR_TAIL_RE = re.compile(rf"(?:سنه|عام){_HSEP_OPT_CAP}\d{{2}}$")
_STATUTE_TITLE_NOUN_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}(?:طعن|طعون|طعنين|تظلم|تظلمات|اشكال|استئناف|استيناف"
    r"|دعاوي|قضايا|شكاوي|محاضر|جنحه|جنح|جنايه|جنايات)(?!\w)"
)
_CASE_TOPIC_WORDS = (
    r"(?:ال)?(?:عمال|عمالي[ه]?|مدني[ه]?|اداري[ه]?|جنح[ه]?|جناي(?:ات|ه)?|اسر[هة]"
    r"|نفق[هة]|تبديد|شرط[هة]|مستانف|تجاري[ه]?|ضريبي[ه]?|ايجار|سرق[هة]|نصب"
    r"|شيك|قتل|ضرب|تعويض|فصل|تعسفي[ه]?|طرد|اخلاء|خلع|طلاق|حضانه|رؤيه|رويه"
    r"|تمكين|تزوير|سب|قذف|احتيال|فسخ|بطلان|صحه|توقيع|نفاذ|مستعجل[ه]?|مباشر[ه]?"
    r"|اقتصادي[ه]?|دستوري[ه]?|تاديبي[ه]?|بتاعت?[يه]|بتاعه|بتاعها"
    r"|اول|ثاني|شمال|جنوب|شرق|غرب|كلي[ه]?|جزئي[ه]?"
    r"|مقيد[ه]?|برقم|رقم(?:ها|ه|هم)?|ارقام|رقمي|قيدت)"
)
_PLACE_OFFICE_PHRASE = (
    r"(?:ب|في[ \t]+)?(?:قسم|مركز|نقطه|بندر|شرطه|محكمه|نيابه|دائره)"
    r"(?:[ \t]+[\u0621-\u064a]+){1,3}"
)
_TOPIC_SLASH_CUE_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}{_CASE_NOUNS}"
    rf"(?:[ \t]+(?:{_PLACE_OFFICE_PHRASE}"
    rf"|{_CASE_TOPIC_WORDS}(?:[ \t]+{_CASE_TOPIC_WORDS}){{0,2}}))(?!\w)$"
)
_TOPIC_YEAR_BETWEEN_RE = re.compile(
    rf"^(?:{_PLACE_OFFICE_PHRASE}"
    rf"|{_CASE_TOPIC_WORDS}(?:[ \t]+{_CASE_TOPIC_WORDS}){{0,2}})$"
)
_BOUNDARY_CASE_ACCOUNT_RE = re.compile(
    r"^(?:ال)?(?:دعو[يا]|قضي[هت]|محضر|جنح[هت]|جناي[هت]|طعن|استئناف|استيناف"
    r"|شكو[يات]|بلاغ|تظلم|اشكال|حصر|عريض[هت]|ملف|حساب|ايبان|ايميل"
    r"|تليفون|موبايل|هاتف|بريد)(?:ي|ه|ها|نا|هم)?$"
)
# Indefinite court/division suffixes (avoids definite statutory adjectives like
# "القانون ... المدني" / "التجاري").
_COURT_SUFFIX_RE = re.compile(rf"^\s*{_COURT_SUFFIX_WORDS}(?!\w)")
_STORED_COURT_SUFFIX_RE = re.compile(
    r"^\s*(?:عمال|جنح|اداري|جنايات|اسره|مستانف|محكمه|دائره"
    r"|جزئي|جزئيه|كلي|كليه|اقتصادي|اقتصاديه|نقض|احوال|شرعي|اموال)(?!\w)"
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
# Folded Arabic allowlist for specific trailing address details after embedded-PII
# splits. Deliberately excludes bare city/governorate names and generic prepositions
# ("امام", "خلف", "بجوار") so those are redacted only in Turn 1 (store_value=False).
_ADDRESS_TAIL_CUE_RE = re.compile(
    r"(?<!\w)(?:(?:ال)?(?:عماره|برج|شقه|دور|طابق|مبني|قطعه|عقار|بلوك|منزل|فيلا"
    r"|شارع|طريق|ميدان|قريه|كمبوند)"
    r"|ش\.|رقم\s+\d+)(?!\w)|(?<!\w)ش(?=\d)"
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
    raw_before = norm[max(0, start - 60) : start]
    seg_before = re.split(r"[\n.،؛!?؟]", raw_before)[-1]
    cue_before = _fold_arabic(seg_before).rstrip(" \t\u00a0:" + _IBAN_INVIS_RAW)
    if _IBAN_CUE_RE.search(cue_before) is not None:
        return True
    sent_before = re.split(r"[\n.؛!?؟]", raw_before)[-1]
    sent_folded = _fold_arabic(sent_before).rstrip(" \t\u00a0:" + _IBAN_INVIS_RAW)
    return _IBAN_CLAUSE_CUE_RE.search(sent_folded) is not None


def _is_valid_intl_iban_grouping(raw: str) -> bool:
    """True when the IBAN text has no dots and uses compact, 4-char, or
    multiple-of-4 grouping (optionally separating country code and check digits)."""
    cleaned = "".join(ch for ch in raw if ch not in _IBAN_INVIS_RAW)
    if "." in cleaned:
        return False
    if all(_is_ascii_alnum(ch) for ch in cleaned):
        return True
    groups = [
        g
        for g in re.split(r"(?:[ \t\u00a0\-\u2010-\u2014\r\n]|(?:\\r)?\\n)+", cleaned)
        if g
    ]
    if not groups or any(not all(_is_ascii_alnum(ch) for ch in g) for g in groups):
        return False
    if (
        len(groups) == 2
        and len(groups[0]) == 2
        and groups[0].isascii()
        and groups[0].isalpha()
        and len(groups[1]) >= 2
        and groups[1][:2].isdigit()
    ):
        return True
    if (
        len(groups) >= 2
        and len(groups[0]) == 2
        and groups[0].isascii()
        and groups[0].isalpha()
        and len(groups[1]) == 2
        and groups[1].isdigit()
    ):
        groups = groups[2:]
    elif (
        len(groups) >= 2
        and len(groups[0]) == 4
        and groups[0][:2].isascii()
        and groups[0][:2].isalpha()
        and groups[0][2:].isdigit()
    ):
        groups = groups[1:]
    if not groups:
        return False
    if len(groups) == 1:
        return True
    return all(len(g) % 4 == 0 for g in groups[:-1]) and 1 <= len(groups[-1]) <= 4


def _skip_iban_sep(norm: str, pos: int, n: int) -> int:
    """Skip up to 3 horizontal IBAN separators plus at most one single newline."""
    sep = 0
    while pos < n and sep < 3 and norm[pos] in _IBAN_SEP_CHARS:
        pos += 1
        sep += 1
    if pos < n and norm[pos] in ("\r", "\n", "\\"):
        nl_pos = -1
        if norm[pos] == "\n":
            nl_pos = pos + 1
        elif norm[pos] == "\r" and pos + 1 < n and norm[pos + 1] == "\n":
            nl_pos = pos + 2
        elif norm[pos] == "\\" and pos + 1 < n and norm[pos + 1] == "n":
            nl_pos = pos + 2
        elif norm[pos : pos + 4] == "\\r\\n":
            nl_pos = pos + 4
        if nl_pos != -1:
            pos = nl_pos
            sep = 0
            while pos < n and sep < 3 and norm[pos] in _IBAN_SEP_CHARS:
                pos += 1
                sep += 1
    return pos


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
            pos = _skip_iban_sep(norm, pos, n)
            if pos >= n or not _is_ascii_alnum(norm[pos]):
                ok = False
                break
            chars.append(norm[pos].upper())
            pos += 1
        if not ok:
            continue
        if m.start() > 0 and _is_ascii_alnum(norm[m.start() - 1]):
            if not (
                m.start() >= 4
                and norm[m.start() - 4 : m.start()].upper() == "IBAN"
                and (m.start() == 4 or not _is_ascii_alnum(norm[m.start() - 5]))
            ):
                continue
        has_attached_currency_suffix = False
        if pos < n and _is_ascii_alnum(norm[pos]):
            tail3 = norm[pos : pos + 3].upper()
            after_ok = pos + 3 >= n or not _is_ascii_alnum(norm[pos + 3])
            if not (tail3 in _ISO_CURRENCY_SUFFIXES and after_ok):
                continue
            has_attached_currency_suffix = True
        if not _is_valid_intl_iban_grouping(norm[m.start() : pos]):
            continue
        if eg_index.overlaps(m.start(), pos):
            continue
        compact = "".join(chars)
        has_attached_iban_prefix = m.start() >= 4 and (
            norm[m.start() - 4 : m.start()].upper() == "IBAN"
        )
        if (has_attached_iban_prefix or has_attached_currency_suffix) and _iban_mod97(
            compact
        ) != 1:
            continue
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
    return before_clause.rstrip(_HSEP_STRIP + ":([|*_-–—\"'«»`#")


def _before_case_clause(norm: str, start: int, window: int = 400) -> str:
    """Return the Arabic-folded clause before ``start``, preserving headings
    across comma-separated 2+ citation lists while stopping at hard breaks."""
    before_window = norm[max(0, start - window) : start]
    if "\n" in before_window:
        # Keep form headings like "رقم الدعوى:\n2345 لسنة 2025" attached.
        before_window = re.sub(r"([:/|*\-–—])[ \t]*\r?\n[ \t]*", r"\1 ", before_window)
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
            next_num_only = bool(
                re.fullmatch(
                    rf"{_NUM_WORD}{_COPULA_OPT}",
                    _fold_arabic(_strip_cue_tail(next_seg)).strip(),
                )
            )
            if (next_num_only and _LAW_CTX_RE.search(_fold_arabic(prev)) is None) or (
                (_LIST_TAIL_CITATION_RE.search(prev) or ends_num)
                and _LIST_ITEM_LEAD_RE.match(next_seg)
            ):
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


def _before_stored_law_window(norm: str, start: int, window: int = 200) -> str:
    """Window for Turn-2 Arabic law checks: crosses commas and single newlines,
    stopping only at hard sentence breaks or blank lines."""
    raw = norm[max(0, start - window) : start]
    parts = re.split(r"[.؛!?؟]|\r?\n[ \t]*\r?\n", raw)
    segment = re.sub(r"[\r\n،]+", " ", parts[-1])
    return _fold_arabic(segment)


_LATIN_NON_LAW_OVERRIDE_RE = re.compile(
    r"(?:\b(?:case|lawsuit|suit|claim|docket|petition|appeal|complaint)\b"
    r"|دعو[يا]|قضي[هت]|محضر|جنح[هت]|جناي[هت]|طعن|ملف|رقم\s+القضيه)",
    re.I,
)
_LATIN_JSON_CASE_TAIL_RE = re.compile(
    r'^"\s*,\s*"(?:\w*_)?(?:case|lawsuit|suit|claim|docket|petition|appeal|complaint)'
    r'\w*"\s*:\s*(?:true|false|\d|"(?!\d{1,7}\s*(?:/|لسن[ةه])))'
    r'|^"\s*,\s*"note"\s*:\s*"[^"]*\b(?:my\s+)?(?:case|lawsuit)\b',
    re.I,
)


def _has_latin_law_without_case_override(
    norm: str, start: int, end: int, *, is_slash: bool
) -> bool:
    """True when a tight English law citation or exact JSON ``"law"`` key
    immediately precedes a case-shaped value without an adjacent case cue."""
    raw = norm[max(0, start - 100) : start]
    folded_raw = _fold_arabic(raw)
    if _LATIN_NON_LAW_OVERRIDE_RE.search(folded_raw) is not None:
        return False
    if _LATIN_JSON_CASE_TAIL_RE.match(norm[end : end + 60]) is not None:
        return False
    if _LATIN_LAW_NUM_RE.search(raw) is not None:
        return True
    if not is_slash:
        return False
    m_tc = _LATIN_LAW_TITLECASE_RE.search(raw)
    if m_tc is not None:
        before_tc = raw[: m_tc.start()]
        if _LATIN_LAW_BLOCK_BEFORE_RE.search(before_tc) is None:
            return True
    return False


def _slash_parts(norm: str, start: int, end: int) -> tuple[int, int] | None:
    parts = [p.strip(_HSEP_STRIP) for p in _ALT_SEP_SPLIT_RE.split(norm[start:end])]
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
    raw_parts = [p.strip(_HSEP_STRIP) for p in _ALT_SEP_SPLIT_RE.split(norm[start:end])]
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


def _is_date_cue_blocked_year(folded_span: str, cue: str) -> bool:
    if not _DATE_CUE_RE.search(cue):
        return False
    m_num = re.match(r"(\d{1,7})", folded_span)
    if m_num is None:
        return False
    num = int(m_num.group(1))
    if _MONTH_CUE_RE.search(cue):
        return 1 <= num <= 12
    return 1 <= num <= 31


def _is_three_part_date(span_text: str) -> bool:
    parts = [p.strip(_HSEP_STRIP) for p in _ALT_SEP_SPLIT_RE.split(span_text)]
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return False
    a, b, c = int(parts[0]), int(parts[1]), int(parts[2])
    return (1 <= a <= 31 and 1 <= b <= 12 and (1900 <= c <= 2099 or c <= 99)) or (
        (1900 <= a <= 2099 or a <= 99) and 1 <= b <= 12 and 1 <= c <= 31
    )


def _has_adjacent_slash_date(norm: str, start: int, end: int) -> bool:
    """True when a plausible month/year slash/dash span sits inside DD/MM/YYYY,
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
    if i >= 0 and norm[i] in _ALT_SEP_CHARS and is_year_b and 1 <= a <= 12:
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
    raw_parts = [p.strip(_HSEP_STRIP) for p in _ALT_SEP_SPLIT_RE.split(norm[start:end])]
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
    if j < n and norm[j] in _ALT_SEP_CHARS and is_year_a and 1 <= b <= 12:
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
    """True when a match touches ``/<digits>`` (or alt-sep) on either side
    (ignoring horizontal whitespace/bidi marks), preventing ``15/5 لسنة 2025``
    and ``1/88/2025`` corruption."""
    i = start - 1
    while i >= 0 and norm[i] in _HSEP_CHARS:
        i -= 1
    if i >= 0 and norm[i] in _ALT_SEP_CHARS:
        i -= 1
        while i >= 0 and norm[i] in _HSEP_CHARS:
            i -= 1
        if i >= 0 and norm[i].isascii() and norm[i].isdigit():
            return True
    j = end
    n = len(norm)
    while j < n and norm[j] in _HSEP_CHARS:
        j += 1
    if j < n and norm[j] in _ALT_SEP_CHARS:
        j += 1
        while j < n and norm[j] in _HSEP_CHARS:
            j += 1
        if j < n and norm[j].isascii() and norm[j].isdigit():
            return True
    return False


_NON_CASE_SLASH_CUE_RE = re.compile(
    r"(?:(?<!\w)(?:ال)?(?:فاتور[ةه]|فاتورت[ي]|فواتير|ايصال|شيك|سند|ميزاني[ةه]"
    r"|قسيم[ةه]|رخص[ةه]|بوليص[ةه](?:\s+الت[أا]مين)?"
    r"|عقد|دفع[ةه]|قسط"
    r"|كشف\s+حساب|سنه\s+ماليه|السنه\s+الماليه|عام\s+مالي|العام\s+المالي)"
    r"|\b(?:invoice|receipt|fiscal\s+year|cheque|check|contract|budget)\b)"
    r"\s*(?:رقم|no\.?|number|#|:)?$",
    re.I,
)
_CASE_FOLLOWUP_TAIL_RE = re.compile(
    r"^\s*[،,;:\-—–]*\s*(?:عن\s+قضيت|في\s+قضيت|في\s+القضيه|دي\s+(?:قضيت|مشكلت|بتاع[هت])"
    r"|قضيتي|مشكلتي|بتاع[هت]|مرفوعه|ضد\s+|وصلت\s+لفين|وصلت\s+لايه"
    r"|اتاجلت|اترفعت|استئناف|استانف|عايز\s+(?:استانف|استئناف)|وعايز\s+(?:استانف|استئناف)"
    r"|ممكن\s+تشوف|محكمه\b|دائره\b|جنح\b|عمال\b|جنايات\b|اداري\b|مدني\b"
    r"|in\s+my\s+case|about\s+my\s+lawsuit)",
    re.I,
)
_JUDICIAL_DECISION_BODY_RE = re.compile(
    r"(?:^|\s)(?:ال)?(?:نياب[هت]|محكم[هت]|قضاء|قضائي[هت]|قاضي|تحقيق"
    r"|دائر[هت]|تاديب|تحكيم"
    r"|فصل|احال[هت]|طعن|حبس|حفظ|استئناف|نقض|تنفيذ|ضبط)(?!\w)"
)
_YEAR_RANGE_CUE_RE = re.compile(
    r"(?:^|\s)(?:من|عام|سنه|بين|حتي|فتره|الفتره|خلال|from|between|during)\s*$",
    re.I,
)
_GENAH_JENAYAT_RE = re.compile(
    r"(?:ال)?جنح(?:ه)?[ \t]+و(?:ال)?جناي(?:ات|ه)"
    r"|(?:ال)?جناي(?:ات|ه)[ \t]+و(?:ال)?جنح(?:ه)?"
)


_STATUTE_TITLE_WORD_RE = re.compile(
    r"^(?:(?:و)?(?:ال)?"
    r"(?:رسوم|اجراءات|تنظيم|احكام|قضائيه|قضائي|توثيق|اصدار|تعديل|حمايه|بشان|شان|"
    r"انشاء|حالات|محكمه|هيئه|دوائر|استئناف|استيناف|طعن|طعون|تظلم|تظلمات|شكاوي|"
    r"دعاوي|دعوي|قضايا|جنح|جنايات|منازعات|مدنيه|اداريه|تجاريه|دستوريه|اسره|"
    r"عمل|مرافعات|اثبات|عقوبات|مدني|تجاري|اداري|ضرائب|جمارك|جنائيه|اقتصاديه|"
    r"رقم|برقم|ب|في|علي|بعض|قانونيه|وزاري|جمهوري|رئاسي|تنفيذي|وزير|رئيس|مجلس|"
    r"محافظ|جمهوريه|دوله|العمل|العامه|الخاصه)"
    r")$"
)
_SINGULAR_ACTIVE_CASE_PREP_RE = re.compile(
    r"(?:^|\s)(?:في|علي|عن|بخصوص|امام|ضد)\s+(?:ال)?(?:دعوي|قضيه|طعن|شكوي|محضر)(?!\w)"
)


def _is_statute_title_between(last_law_match: str, between_raw: str) -> bool:
    """True only for tight Egyptian statute-title phrases containing a case word
    (e.g. 'قانون رسوم الدعاوى رقم ...', 'قانون الرسوم القضائية ورسوم التوثيق في
    القضايا رقم ...'), never ordinary prose mentioning a law and a real lawsuit."""
    if not re.search(
        r"(?:^|\s)(?:ال)?(?:قانون|قوانين|قانونين|مرسوم|مراسيم|مرسومين"
        r"|لائحه|لايحه|لوائح)(?!\w)",
        last_law_match,
    ):
        return False
    if re.search(r"[\d:،؛\-–—]", between_raw):
        return False
    if _SINGULAR_ACTIVE_CASE_PREP_RE.search(between_raw):
        return False
    if _CASE_CTX_RE.search(between_raw) is None:
        return False
    tokens = between_raw.split()
    if not tokens or len(tokens) > 8:
        return False
    return all(_STATUTE_TITLE_WORD_RE.fullmatch(t) for t in tokens)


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
    if not stored_mode and last_match is not None:
        between_raw = cue[last_law:].strip()
        if _is_statute_title_between(last_match.group(0), between_raw):
            return True
    if stored_mode:
        between = cue[last_law:].strip()
        if re.search(r"(?:^|\s|ال|ب|ل|و|ف)قرار(?:ين|ات)?(?:\s|$)", last_match.group(0)):
            if _JUDICIAL_DECISION_BODY_RE.search(between) is not None:
                return False
        # Strip earlier citations inside a law list so
        # "القانونين رقمي 12 لسنة 2003 و14 لسنة 2025" reduces between -> "رقمي".
        between = re.sub(
            r"\d{1,7}\s+(?:ل?(?:سنه|عام)\s+\d{2,4})\s*(?:و|،)?\s*",
            " ",
            between,
        )
        between = re.sub(r"\d{1,7}/\d{2,4}\s*(?:و|،)?\s*", " ", between)
        between = " ".join(between.split()).rstrip("و،").strip()
        if re.search(
            r"(?:^|\s)(?:علي|في|عن|ضد|امام|بخصوص|حول|مع|ل|ب)"
            r"(?:\s+(?:و?ب?رقم|رقمي|ارقام))?$",
            between,
        ):
            return False
        has_num_intro = bool(re.search(r"(?:^|\s)(?:و?ب?رقم|رقمي|ارقام)$", between))
        if re.search(
            r"(?:^|\s)(?:ايه|هل|ماذا|ينطبق|يطبق|بيطبق|يسري|يقول|بيقول"
            r"|يشمل|يغطي|يخص|يتعلق|يذكر|رفض|قبول|تاجيل|ارجو|مراجعه|ملف)(?=\s|$)",
            between,
        ):
            return False
        if not has_num_intro:
            if re.search(
                r"(?:^|\s)(?:لا|لم|لن|ليس|ليست|تم|يحكم|عليا|مرفوعه)(?=\s|$)",
                between,
            ):
                return False
            if len(between.split()) > 3:
                return False
        elif re.search(
            r"(?:^|\s)(?:لا|لم|لن|ليس|ليست|تم)(?=\s|$)", between
        ) and not re.search(r"تم\s+اصدار[هه]\s+برقم$", between):
            return False
    if stored_mode and (
        _COURT_SUFFIX_RE.match(after_window)
        or _STORED_COURT_SUFFIX_RE.match(after_window)
        or _CASE_FOLLOWUP_TAIL_RE.match(after_window)
    ):
        return False
    m_dir = _DIRECT_OVERRIDE_RE.search(cue)
    if m_dir is not None:
        # Still protect statute titles like "قانون الطعن رقم 57 لسنة 1959",
        # "قانون استئناف الجنايات رقم 1 لسنة 2024", "قانون الجنايات والجنح",
        # and "قانون تنظيم الشكاوى والتظلمات رقم 10 لسنة 2020".
        cue_head = re.sub(rf"[ \t]+{_NUM_WORD}{_COPULA_OPT}$", "", cue)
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
    if stored_mode:
        # In stored mode, require an explicit case word directly introducing the
        # number to override a nearby law citation (handles commas/newlines/verbs).
        return True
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


def _has_cue_or_coord_head(
    norm: str, start: int, cue: str, head_re: re.Pattern[str]
) -> bool:
    if head_re.search(cue):
        return True
    pos = start
    for _ in range(50):
        if (
            pos <= 0
            or norm[pos - 1] not in ("،", "و", "-", ":")
            and norm[pos - 1] not in _HSEP_CHARS
        ):
            return False
        list_start = max(0, pos - 80)
        sep_m = _LIST_PREV_CITATION_RE.search(norm[list_start:pos])
        if sep_m is not None:
            c_start = list_start + sep_m.start()
            head_cue = _strip_cue_tail(_before_case_clause(norm, c_start))
            if head_re.search(head_cue):
                return True
            pos = c_start
            continue
        slice_start = max(0, pos - 24)
        coord = _COORD_FIRST_NUM_RE.search(norm[slice_start:pos])
        if coord is not None:
            c_start = slice_start + coord.start(1)
            head_cue = _strip_cue_tail(_before_case_clause(norm, c_start))
            if head_re.search(head_cue):
                return True
            pos = c_start
            continue
        return False
    return False


def _has_direct_case_or_coord_head(norm: str, start: int, cue: str) -> bool:
    return _has_cue_or_coord_head(norm, start, cue, _DIRECT_CASE_OR_NUM_RE)


def _has_explicit_num_or_coord_head(norm: str, start: int, cue: str) -> bool:
    return _has_cue_or_coord_head(norm, start, cue, _EXPLICIT_NUM_CUE_RE)


def _extend_coordinated_case_start(norm: str, start: int, prev_end: int) -> int:
    """Extend a case-number match back over coordinated leading numbers sharing
    the same year (O(K), no fixed step cap), checking the head cue once."""
    cand_start = start
    while True:
        slice_start = max(prev_end, cand_start - 64)
        coord = _COORD_FIRST_NUM_RE.search(norm[slice_start:cand_start])
        if coord is None:
            break
        c_start = slice_start + coord.start(1)
        if c_start < prev_end:
            break
        cand_start = c_start
    if cand_start < start:
        head_cue = _strip_cue_tail(_before_case_clause(norm, cand_start))
        raw_pre_en = norm[max(0, cand_start - 60) : cand_start]
        if not (
            _DIRECT_CASE_OR_NUM_RE.search(head_cue)
            or _CASE_CTX_RE.search(head_cue)
            or _LATIN_CASE_OVERRIDE_RE.search(raw_pre_en)
        ):
            return start
    return cand_start


_LATIN_EXPLICIT_NUM_CUE_RE = re.compile(r"(?:no\.?|number|#|id|[:=])[\s\"'(\-]*$", re.I)


_PRECEDING_STATUTE_LINE_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}(?:قانون|قوانين|قانونين|مرسوم|مراسيم|مرسومين"
    r"|لائحه|لايحه|لوائح|ماده|الماده|جريده\s+رسميه|الجريده\s+الرسميه)(?!\w)"
)
_PRECEDING_LAW_SENT_RE = re.compile(
    r"(?:بشان|وفقا|طبقا|بموجب|قانون|الجريده\s+الرسميه|العدد)"
)


def _has_preceding_law_context(norm: str, start: int) -> bool:
    """True when the sentence, an immediately preceding statute sentence (for
    bare 'رقم N لسنة YYYY'), or up to 3 preceding non-empty lines carry law /
    article / Gazette context with no later case word before ``start``."""
    raw_pre = norm[max(0, start - 240) : start]
    segs = re.split(r"[.؛!?؟\n]", raw_pre)
    sent = _fold_arabic(segs[-1])
    last_law = max((m.end() for m in _LAW_CTX_RE.finditer(sent)), default=-1)
    if last_law >= 0 and _CASE_CTX_RE.search(sent[last_law:]) is None:
        return True
    if len(segs) >= 2 and re.fullmatch(
        rf"{_NUM_WORD}{_COPULA_OPT}", _strip_cue_tail(sent).strip()
    ):
        prev_seg = _fold_arabic(segs[-2])
        if (
            _PRECEDING_LAW_SENT_RE.search(prev_seg) is not None
            and _CASE_CTX_RE.search(prev_seg) is None
        ):
            return True
    last_nl = norm.rfind("\n", 0, start)
    if last_nl != -1 and start - last_nl <= 160:
        prev_lines = [ln.strip() for ln in norm[:last_nl].splitlines() if ln.strip()]
        for ln in reversed(prev_lines[-3:]):
            prev_f = _fold_arabic(ln)
            if _CASE_CTX_RE.search(prev_f) is not None:
                break
            if _PRECEDING_STATUTE_LINE_RE.search(prev_f) is not None:
                return True
    return False


def _is_case_number_context(
    norm: str,
    start: int,
    end: int,
    *,
    require_before_keyword: bool = False,
    require_explicit_cue: bool = False,
    has_mid_court: bool = False,
) -> bool:
    """True when ``norm[start:end]`` sits in a case/report context, not a law."""
    # Check English case cue first (works even without Arabic in the window).
    raw_pre_en = norm[max(0, start - 60) : start]
    latin_case_cue = (
        _LATIN_CASE_OVERRIDE_RE.search(raw_pre_en) is not None
        and _LATIN_LAW_TIGHT_RE.search(raw_pre_en) is None
    )
    if latin_case_cue:
        if require_before_keyword and (
            _is_date_or_year_range_slash(norm, start, end)
            or _is_plausible_day_month_slash(norm, start, end)
        ):
            return _LATIN_EXPLICIT_NUM_CUE_RE.search(raw_pre_en) is not None
        return True
    win_ar = norm[max(0, start - 400) : end + 40]
    if not any("\u0600" <= ch <= "\u06ff" for ch in win_ar):
        return False
    before_clause = _before_case_clause(norm, start)
    cue = _strip_cue_tail(before_clause)
    after_window = _fold_arabic(norm[end : end + 40])
    folded_span = _fold_arabic(norm[start:end])

    if _ARTICLE_CLAUSE_CUE_RE.search(cue):
        return False

    if has_mid_court:
        if not (
            _DIRECT_OVERRIDE_RE.search(cue)
            or _has_direct_case_or_coord_head(norm, start, cue)
        ):
            return False

    if not require_before_keyword and _is_judicial_year(folded_span):
        if _has_law_without_case_override(before_clause, after_window):
            return False
        return True

    last_case_match = None
    for m in _CASE_CTX_RE.finditer(before_clause):
        last_case_match = m
    last_case = last_case_match.end() if last_case_match is not None else -1

    if not require_before_keyword and not _is_judicial_year(folded_span):
        if _is_date_cue_blocked_year(folded_span, cue):
            return False
        if _TWO_DIGIT_YEAR_TAIL_RE.search(folded_span):
            if _DURATION_AFTER_RE.match(after_window):
                return False
            if _BARE_YEAR_WORD_RE.search(folded_span) and not (
                _has_explicit_num_or_coord_head(norm, start, cue)
                or _COURT_SUFFIX_RE.match(after_window)
            ):
                return False
        if not (
            _has_direct_case_or_coord_head(norm, start, cue)
            or _COURT_SUFFIX_RE.match(after_window)
        ):
            if last_case < 0:
                de_brack = (
                    folded_span.replace("(", "")
                    .replace(")", "")
                    .replace("[", "")
                    .replace("]", "")
                )
                if (
                    not cue.strip()
                    and not _has_preceding_law_context(norm, start)
                    and _LSANA_4DIGIT_RE.search(de_brack)
                    and not _DURATION_AFTER_RE.match(after_window)
                ):
                    return True
                return False
            between = cue[last_case:].strip()
            if not between:
                return False
            if _TOPIC_YEAR_BETWEEN_RE.match(between) is None:
                words = between.split()
                if not (
                    1 <= len(words) <= 5
                    and _LSANA_4DIGIT_RE.search(folded_span) is not None
                    and _BETWEEN_DISQUALIFY_RE.search(between) is None
                ):
                    return False

    if require_before_keyword:
        if _is_date_cue_blocked_slash(norm, start, end, cue):
            return False
        is_date_like = _is_date_or_year_range_slash(
            norm, start, end
        ) or _is_plausible_day_month_slash(norm, start, end)
        if is_date_like and not _has_explicit_num_or_coord_head(norm, start, cue):
            return False
        if require_explicit_cue:
            if not (
                _DIRECT_OVERRIDE_RE.search(cue)
                or (
                    last_case >= 0 and _has_explicit_num_or_coord_head(norm, start, cue)
                )
            ):
                return False
        elif not (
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
    if not require_before_keyword and re.fullmatch(
        rf"{_NUM_WORD}{_COPULA_OPT}", cue.strip()
    ):
        de_brack = (
            folded_span.replace("(", "")
            .replace(")", "")
            .replace("[", "")
            .replace("]", "")
        )
        if (
            not _has_preceding_law_context(norm, start)
            and _LSANA_4DIGIT_RE.search(de_brack)
            and not _DURATION_AFTER_RE.match(after_window)
        ):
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
    if _has_adjacent_slash_token(folded_norm, start, end):
        return False
    if is_slash and _has_adjacent_slash_date(folded_norm, start, end):
        return False
    # Fast-path: pure numeric/whitespace context (e.g. "88/2025 " * 2000) cannot
    # contain any date/article/law cue or court suffix; only check date-like values.
    fast_pre = folded_norm[max(0, start - 200) : start]
    if is_slash and not any(ch.isalpha() for ch in fast_pre):
        if not (
            _is_date_or_year_range_slash(folded_norm, start, end)
            or _is_plausible_day_month_slash(folded_norm, start, end)
        ):
            return True
    before_clause = _before_case_clause(folded_norm, start)
    cue = _strip_cue_tail(before_clause)
    if _ARTICLE_CLAUSE_CUE_RE.search(cue):
        return False
    after_window = _fold_arabic(folded_norm[end : end + 40])
    folded_span = _fold_arabic(val_norm)
    raw_slash_line = re.split(r"[\n؛!?؟]", fast_pre)[-1]
    raw_slash_cue = _fold_arabic(_strip_cue_tail(raw_slash_line))
    if is_slash:
        if _is_date_cue_blocked_slash(folded_norm, start, end, cue):
            return False
        m_nc = _NON_CASE_SLASH_CUE_RE.search(cue) or _NON_CASE_SLASH_CUE_RE.search(
            raw_slash_cue
        )
        if m_nc is not None:
            if not _STORED_COURT_SUFFIX_RE.match(
                after_window
            ) and not _CASE_FOLLOWUP_TAIL_RE.match(after_window):
                return False
        is_yr_range = _is_date_or_year_range_slash(folded_norm, start, end)
        is_day_mo = _is_plausible_day_month_slash(folded_norm, start, end)
        if is_yr_range or is_day_mo:
            has_non_session_direct_case = bool(
                _DIRECT_CASE_OR_NUM_RE.search(cue)
                and not re.search(
                    r"(?:^|\s)(?:جلسه|موعد|تاريخ|يوم|شهر)\s+"
                    rf"{_PROCLITIC}{_CASE_NOUNS}$",
                    cue,
                )
            )
            has_yr_range_cue = is_yr_range and (
                _YEAR_RANGE_CUE_RE.search(cue) is not None
            )
            if has_yr_range_cue:
                return False
            parts = _slash_parts(folded_norm, start, end) if is_yr_range else None
            is_year_year = bool(
                parts is not None
                and 1900 <= parts[0] <= 2099
                and 1900 <= parts[1] <= 2099
            )
            if is_year_year and not is_day_mo:
                # Fail-closed for stored year-like cases (e.g. "2010/2025",
                # "شوف 2010/2025"): only range/non-case cues above suppress them.
                pass
            elif not (
                _has_explicit_num_or_coord_head(folded_norm, start, cue)
                or has_non_session_direct_case
                or _STORED_COURT_SUFFIX_RE.match(after_window)
                or _CASE_FOLLOWUP_TAIL_RE.match(after_window)
            ):
                return False
    if not is_slash:
        if _is_date_cue_blocked_year(folded_span, cue):
            return False
        if _TWO_DIGIT_YEAR_TAIL_RE.search(folded_span) and _DURATION_AFTER_RE.match(
            after_window
        ):
            return False
        if _BARE_YEAR_WORD_RE.search(folded_span):
            lead_m = re.match(r"^\d+", val_norm)
            if lead_m is not None and int(lead_m.group(0)) <= 31:
                if not (
                    _CASE_CTX_RE.search(cue)
                    or _DIRECT_CASE_OR_NUM_RE.search(cue)
                    or _STORED_COURT_SUFFIX_RE.match(after_window)
                    or _CASE_FOLLOWUP_TAIL_RE.match(after_window)
                ):
                    return False
    if _has_latin_law_without_case_override(folded_norm, start, end, is_slash=is_slash):
        return False
    if not any(ch.isalpha() for ch in fast_pre):
        return True
    raw_stored_tail = re.split(r"[.؛!?؟]|\r?\n[ \t]*\r?\n", fast_pre)[-1]
    if "،" in raw_stored_tail or "," in raw_stored_tail:
        comma_parts = re.split(r"[،,]", raw_stored_tail)
        after_comma = _fold_arabic(comma_parts[-1])
        before_comma = _fold_arabic("،".join(comma_parts[:-1]))
        if _has_law_without_case_override(after_comma, after_window, stored_mode=True):
            return False
        # Preserve "قانون العمل، رقم 14 لسنة 2025" AND comma-separated law lists
        # ("القانونين 12 لسنة 2003، 14 لسنة 2025، و15 لسنة 2025") while rejecting
        # spoofed law-before-comma cases (e.g. "قانون العمل، راجع رقم 1234",
        # "قانون 15 لسنة 2020، رقم 1234", "قضيتي عن قانون العمل، وبرقم 1234").
        is_law_list_item = (
            after_comma.strip() in {"", "و", "رقم", "برقم", "رقمي", "ارقام"}
            and _CASE_CTX_RE.search(before_comma) is None
            and _STATUTORY_LAW_RE.search(before_comma) is not None
            and re.search(
                r"(?:^|\s)(?:ال)?(?:قانونين|قوانين|مراسيم|لوائح|قرارات)(?!\w)",
                before_comma,
            )
            is not None
            and _has_law_without_case_override(
                _fold_arabic(re.sub(r"[،,]+", " ", raw_stored_tail)),
                after_window,
                stored_mode=True,
            )
        )
        allows_cross_comma = is_law_list_item or (
            re.fullmatch(r"ب?رقم", after_comma.strip()) is not None
            and re.search(r"\d\s*$", before_comma) is None
            and _CASE_CTX_RE.search(before_comma) is None
        )
        if not allows_cross_comma:
            return True
    stored_law_window = _before_stored_law_window(folded_norm, start)
    if stored_law_window.isascii():
        return True
    if _has_law_without_case_override(
        stored_law_window, after_window, stored_mode=True
    ):
        return False
    # Blank-line law heading: "قانون العمل\n\nرقم 14 لسنة 2025" or
    # "قانون العمل:\n\nرقم 14 لسنة 2025".
    after_blank = re.split(r"\r?\n[ \t]*\r?\n", fast_pre)
    if len(after_blank) >= 2:
        tail_folded = _fold_arabic(after_blank[-1]).strip()
        prev_lines = [ln.strip() for ln in after_blank[-2].splitlines() if ln.strip()]
        prev_line = prev_lines[-1] if prev_lines else ""
        prev_core = prev_line.rstrip(": \t")
        prev_folded = _fold_arabic(prev_core)
        if (
            tail_folded in {"", "رقم", "برقم", "رقمي", "ارقام"}
            and prev_core
            and len(prev_core.split()) <= 5
            and not re.search(r"[.؟?!،؛:]", prev_core)
            and not re.match(
                r"^(?:بسبب|حيث|لان|عن|في|من|طبقا|وفقا|بموجب|حول|بخصوص|بشان)\b",
                prev_folded,
            )
            and not _CASE_FOLLOWUP_TAIL_RE.match(after_window)
            and _CASE_CTX_RE.search(prev_folded) is None
            and _has_law_without_case_override(
                f"{prev_folded} {tail_folded}".strip(),
                after_window,
                stored_mode=True,
            )
        ):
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
        j = _skip_iban_sep(norm, pos, n)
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

        # Run unbroken 25-28 digit EG IBANs BEFORE _EG_IBAN_RE so a 25-digit run
        # stops at the space and never lets _EG_IBAN_RE swallow a trailing " 50".
        eg_ibans: list[Span] = [
            Span(
                entity_type=EntityType.IBAN,
                start=m.start(),
                end=m.end(),
                text=text[m.start() : m.end()],
            )
            for m in _EG_IBAN_UNBROKEN_RE.finditer(norm)
        ]
        eg_index = _IntervalIndex(eg_ibans)
        for m in _EG_IBAN_RE.finditer(norm):
            start, end = m.start(), m.end()
            if eg_index.overlaps(start, end):
                continue
            if _EG_CURRENCY_AFTER_RE.match(norm[end : end + 20]):
                trim_m = _EG_BANK_GROUP_TRIM_RE.match(norm[start:end])
                if trim_m is not None:
                    end = start + trim_m.end("base")
            eg_ibans.append(
                Span(
                    entity_type=EntityType.IBAN,
                    start=start,
                    end=end,
                    text=text[start:end],
                )
            )
        eg_index = _IntervalIndex(eg_ibans)
        for m in _EG_IBAN_GROUPED_RE.finditer(norm):
            start, end = m.start(), m.end()
            if eg_index.overlaps(start, end):
                continue
            extra2 = m.span("extra2")
            if extra2 != (-1, -1) and _EG_CURRENCY_AFTER_RE.match(norm[end : end + 20]):
                end = extra2[0]
            eg_ibans.append(
                Span(
                    entity_type=EntityType.IBAN,
                    start=start,
                    end=end,
                    text=text[start:end],
                )
            )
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

        email_spans = _find_emails(norm, text)
        spans.extend(email_spans)
        structured_spans.extend(email_spans)

        def _inherits_list_ctx(prev_end: int, m_start: int) -> bool:
            if prev_end < 0 or m_start < prev_end or m_start - prev_end > 60:
                return False
            gap = norm[prev_end:m_start]
            if any(ch in gap for ch in "\n.؛!?؟"):
                return False
            folded_gap = _fold_arabic(gap)
            if _LAW_CTX_RE.search(folded_gap) is not None:
                return False
            return _LIST_JOIN_RE.fullmatch(folded_gap) is not None

        case_year_spans: list[Span] = []
        prev_year_end = -1
        for m in _CASE_NUMBER_YEAR_RE.finditer(norm):
            prev_end = case_year_spans[-1].end if case_year_spans else 0
            cand_start = _extend_coordinated_case_start(norm, m.start(), prev_end)
            has_mid = m.group("mid_court") is not None
            if has_mid:
                tail_after_mid = _fold_arabic(m.group(0)[len(m.group("mid_court")) :])
                has_l_year = bool(re.search(r"لسن[هة]", tail_after_mid))
                if not is_valid_mid_court(m.group("mid_court"), has_l_year=has_l_year):
                    continue
            inherited = _inherits_list_ctx(prev_year_end, cand_start)
            if inherited:
                cue = _strip_cue_tail(_before_case_clause(norm, cand_start))
                folded_span = _fold_arabic(norm[cand_start : m.end()])
                if _ARTICLE_CLAUSE_CUE_RE.search(cue) or _is_date_cue_blocked_year(
                    folded_span, cue
                ):
                    inherited = False
            if inherited or _is_case_number_context(
                norm, cand_start, m.end(), has_mid_court=has_mid
            ):
                span = Span(
                    entity_type=EntityType.CASE_NUMBER,
                    start=cand_start,
                    end=m.end(),
                    text=text[cand_start : m.end()],
                )
                case_year_spans.append(span)
                spans.append(span)
                structured_spans.append(span)
                prev_year_end = m.end()

        case_year_index = _IntervalIndex(case_year_spans)
        for m in _CASE_NUMBER_Q_SLASH_RE.finditer(norm):
            start, end = m.start(), m.end()
            if case_year_index.overlaps(start, end) or iban_index.overlaps(start, end):
                continue
            if _is_case_number_context(norm, start, end, require_before_keyword=True):
                span = Span(
                    entity_type=EntityType.CASE_NUMBER,
                    start=start,
                    end=end,
                    text=text[start:end],
                )
                case_year_spans.append(span)
                spans.append(span)
                structured_spans.append(span)
        for m in _CASE_NUMBER_OF_RE.finditer(norm):
            start, end = m.start(), m.end()
            if iban_index.overlaps(start, end):
                continue
            raw_pre_en = norm[max(0, start - 60) : start]
            if (
                _LATIN_CASE_OVERRIDE_RE.search(raw_pre_en) is not None
                and _LATIN_LAW_TIGHT_RE.search(raw_pre_en) is None
            ):
                span = Span(
                    entity_type=EntityType.CASE_NUMBER,
                    start=start,
                    end=end,
                    text=text[start:end],
                )
                case_year_spans.append(span)
                spans.append(span)
                structured_spans.append(span)

        case_year_index = _IntervalIndex(case_year_spans)
        case_slash_spans: list[Span] = []
        prev_slash_end = -1
        prev_slash_explicit = False
        for m in _CASE_NUMBER_SLASH_RE.finditer(norm):
            start, end = m.start(), m.end()
            if case_year_index.overlaps(start, end) or iban_index.overlaps(start, end):
                continue
            if _is_three_part_date(norm[start:end]) or _has_adjacent_slash_date(
                norm, start, end
            ):
                continue
            prev_any_end = max(
                (
                    s.end
                    for s in structured_spans
                    if s.entity_type is EntityType.CASE_NUMBER and s.end <= start
                ),
                default=-1,
            )
            prev_end = max(0, prev_any_end)
            cand_start = _extend_coordinated_case_start(norm, start, prev_end)
            inherited = _inherits_list_ctx(prev_any_end, cand_start)
            if inherited and prev_any_end != prev_slash_end:
                prev_slash_explicit = True
            if inherited:
                cue = _strip_cue_tail(_before_case_clause(norm, cand_start))
                is_date_like = _is_date_or_year_range_slash(
                    norm, start, end
                ) or _is_plausible_day_month_slash(norm, start, end)
                if (
                    _ARTICLE_CLAUSE_CUE_RE.search(cue)
                    or _is_date_cue_blocked_slash(norm, cand_start, end, cue)
                    or (is_date_like and not prev_slash_explicit)
                ):
                    inherited = False
            accepted_fresh = False
            if not inherited:
                accepted_fresh = _is_case_number_context(
                    norm, cand_start, end, require_before_keyword=True
                )
            if inherited or accepted_fresh:
                span = Span(
                    entity_type=EntityType.CASE_NUMBER,
                    start=cand_start,
                    end=end,
                    text=text[cand_start:end],
                )
                case_slash_spans.append(span)
                spans.append(span)
                structured_spans.append(span)
                prev_slash_end = end
                if accepted_fresh:
                    head_cue = _strip_cue_tail(_before_case_clause(norm, cand_start))
                    raw_pre_en = norm[max(0, cand_start - 60) : cand_start]
                    prev_slash_explicit = bool(
                        _DIRECT_OVERRIDE_RE.search(head_cue)
                        or _has_explicit_num_or_coord_head(norm, cand_start, head_cue)
                        or _LATIN_EXPLICIT_NUM_CUE_RE.search(raw_pre_en)
                    )

        case_alt_block = _IntervalIndex(structured_spans)
        case_alt_spans: list[Span] = []
        for m in _CASE_NUMBER_ALT_SEP_RE.finditer(norm):
            start, end = m.start(), m.end()
            if case_alt_block.overlaps(start, end):
                continue
            if _is_three_part_date(norm[start:end]) or _has_adjacent_slash_date(
                norm, start, end
            ):
                continue
            prev_any_end = max(
                (
                    s.end
                    for s in structured_spans
                    if s.entity_type is EntityType.CASE_NUMBER and s.end <= start
                ),
                default=-1,
            )
            prev_end = max(0, prev_any_end)
            cand_start = _extend_coordinated_case_start(norm, start, prev_end)
            inherited = _inherits_list_ctx(prev_any_end, cand_start)
            if inherited:
                cue = _strip_cue_tail(_before_case_clause(norm, cand_start))
                if _ARTICLE_CLAUSE_CUE_RE.search(cue) or _is_date_cue_blocked_slash(
                    norm, cand_start, end, cue
                ):
                    inherited = False
            if inherited or _is_case_number_context(
                norm,
                cand_start,
                end,
                require_before_keyword=True,
                require_explicit_cue=True,
            ):
                span = Span(
                    entity_type=EntityType.CASE_NUMBER,
                    start=cand_start,
                    end=end,
                    text=text[cand_start:end],
                )
                case_alt_spans.append(span)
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
                    is_single_digit = len(final_text) == 1 and final_text.isdigit()
                    if len(final_text) >= 2 or is_single_digit:
                        has_tail_cue = not is_single_digit and bool(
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
