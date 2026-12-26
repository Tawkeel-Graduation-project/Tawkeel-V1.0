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
_HSEP = r"[ \t\u00a0\u200b-\u200f\u061c\ufeff]+"
_HSEP_OPT = r"[ \t\u00a0\u200b-\u200f\u061c\ufeff]*"
_ARABIC_MARK_OPT = r"[\u064b-\u065f\u0670\u0640]*"

# Form A: "<digits> [ل]سنة <year>" (disambiguated from laws/decrees below).
_CASE_NUMBER_YEAR_RE = re.compile(
    rf"(?<!\d)\d{{1,7}}{_HSEP}"
    rf"(?:ل{_ARABIC_MARK_OPT})?س{_ARABIC_MARK_OPT}ن{_ARABIC_MARK_OPT}[ةه]{_ARABIC_MARK_OPT}"
    rf"{_HSEP}(?:19|20)\d{{2}}(?!\d)"
)
# Form B: "<digits>/<year>" or RTL "<year>/<digits>" gated by explicit case context.
_CASE_NUMBER_SLASH_RE = re.compile(
    rf"(?<![\d/])"
    rf"(?:\d{{1,7}}{_HSEP_OPT}/{_HSEP_OPT}(?:19|20)\d{{2}}"
    rf"|(?:19|20)\d{{2}}{_HSEP_OPT}/{_HSEP_OPT}\d{{1,7}})"
    rf"(?!\d)(?!{_HSEP_OPT}/\d)"
)
_DATE_SLASH_BEFORE_RE = re.compile(rf"\d{_HSEP_OPT}/{_HSEP_OPT}$")
_DATE_CUE_RE = re.compile(r"(?:^|\W)(?:ب?تاريخ|يوم|ل?شهر)\s*$")
_LIST_JOIN_RE = re.compile(r"^[\s\u00a0،و\-]+(?:و?ب?رقم[\s\u00a0:]*)?$")

# Do NOT include ":" so form headers like "رقم الدعوى: ٢٣٤٥ لسنة ٢٠٢٥" keep context.
_CLAUSE_SPLIT_RE = re.compile(r"[\n.،؛!?؟]")
_ARABIC_FOLD_TABLE = str.maketrans(
    {"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي"}
)
_ARABIC_MARKS_RE = re.compile(r"[\u064b-\u065f\u0670\u0640]")
_PROCLITIC = r"(?:[وف]?(?:[بلك]?ال|لل|[بلك]))?"

_LAW_CTX_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}"
    r"(?:قانون|قوانين|قرار|قرارات|مرسوم|مراسيم|لائحه|لايحه|لوائح"
    r"|اتفاقيه|اتفاقيات|معاهده|معاهدات|تعميم|منشور|دستور)(?!\w)"
)
_CASE_CTX_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}"
    r"(?:دعوي|دعاوي|قضيه|قضايا|محضر|محاضر|جنحه|جنح|جنايه|جنايات"
    r"|طعن|طعون|استئناف|استيناف|اشكال|تظلم|حصر|عريضه|بلاغ"
    r"|مقيده|مقيد|قيدت|امر\s+اداء)(?!\w)"
)
# Distinct case-filing keywords allowed to override an earlier law keyword in
# the same clause (excludes title nouns like الطعن / التظلم and institutional
# plurals like "قانون هيئة قضايا الدولة").
_CASE_OVERRIDE_RE = re.compile(
    rf"(?<!\w){_PROCLITIC}"
    r"(?:دعوي|قضيه|محضر|جنحه|جنايه|بلاغ|استئناف|استيناف|مقيده|قيدت)(?!\w)"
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
    r"|والدعوى|والدعوي|والقضية|والقضيه|والمحضر)\b)[^\n،؛.!?@]){3,60}"
)
_ADDRESS_PREFIX_RE = re.compile(
    r"^(?:شارع|ش\.?|طريق|ميدان|حي|قرية|قريه|عمارة|عماره|برج)\s+"
)

# Reject tokens immediately followed by ASCII/Arabic-Indic digits so 2-letter
# IBAN prefixes (e.g. "EG38...") are never absorbed into a person's name.
_WORD_TOKEN = r"[A-Za-z\u0621-\u064A]{2,}(?![0-9\u0660-\u0669\u06f0-\u06f9])"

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
        "قضية",
        "قضيه",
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

    def first_overlap_start(self, start: int, end: int) -> int | None:
        idx = bisect.bisect_right(self._ends, start)
        if idx < len(self._starts) and self._starts[idx] < end:
            return self._starts[idx]
        return None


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
        if _iban_mod97(compact) != 1:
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


def _is_case_number_context(
    norm: str,
    start: int,
    end: int,
    *,
    require_before_keyword: bool = False,
) -> bool:
    """True when ``norm[start:end]`` sits in a case/report context, not a law."""
    before_window = norm[max(0, start - 120) : start]
    # Keep only text after the last sentence/clause break and after any earlier
    # "<digits> [ل]سنة <year>" citation so earlier citations do not bleed across.
    before_clause_raw = _CLAUSE_SPLIT_RE.split(before_window)[-1]
    prev_citations = list(_CASE_NUMBER_YEAR_RE.finditer(before_clause_raw))
    if prev_citations:
        tail = before_clause_raw[prev_citations[-1].end() :]
        # Preserve the pre-citation heading for coordinated lists ("و" / "و رقم"),
        # but trim when a new phrase/keyword introduces a different citation.
        if tail and not _LIST_JOIN_RE.fullmatch(_fold_arabic(tail)):
            before_clause_raw = tail
    before_clause = _fold_arabic(before_clause_raw)

    if require_before_keyword and _DATE_CUE_RE.search(before_clause):
        return False

    last_law = max((m.end() for m in _LAW_CTX_RE.finditer(before_clause)), default=-1)
    if last_law >= 0:
        # When a law/decree keyword appeared in this segment, only a distinct
        # case-filing keyword (not a title noun like الطعن/التظلم) can override it.
        last_override = max(
            (m.end() for m in _CASE_OVERRIDE_RE.finditer(before_clause)), default=-1
        )
        return last_override > last_law

    last_case = max((m.end() for m in _CASE_CTX_RE.finditer(before_clause)), default=-1)
    if last_case >= 0:
        return True
    if require_before_keyword:
        return False

    after_window = _fold_arabic(norm[end : end + 40])
    return bool(_COURT_SUFFIX_RE.match(after_window))


def _trim_person_name(
    raw_name: str,
    base_start: int,
    *,
    after_role: bool = False,
    blocked: _IntervalIndex | None = None,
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
        if blocked is not None and blocked.overlaps(
            base_start + w.start(), base_start + w.end()
        ):
            break
        if (after_role or idx > 0) and w.group(0) in _NON_NAME_WORDS:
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
                span = Span(
                    entity_type=EntityType.CASE_NUMBER,
                    start=m.start(),
                    end=m.end(),
                    text=text[m.start() : m.end()],
                )
                case_year_spans.append(span)
                spans.append(span)
                structured_spans.append(span)

        case_year_index = _IntervalIndex(case_year_spans)
        for m in _CASE_NUMBER_SLASH_RE.finditer(norm):
            start, end = m.start(), m.end()
            if case_year_index.overlaps(start, end) or iban_index.overlaps(start, end):
                continue
            if _DATE_SLASH_BEFORE_RE.search(norm[max(0, start - 10) : start]):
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
            overlap_start = structured_index.first_overlap_start(m.start(), end)
            if overlap_start is not None:
                raw = norm[m.start() : overlap_start].rstrip(" \t\u00a0،؛:.-")
                end = m.start() + len(raw)
            if end > m.start():
                body = _ADDRESS_PREFIX_RE.sub("", raw).strip()
                if len(body) >= 3:
                    spans.append(
                        Span(
                            entity_type=EntityType.ADDRESS,
                            start=m.start(),
                            end=end,
                            text=text[m.start() : end],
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
