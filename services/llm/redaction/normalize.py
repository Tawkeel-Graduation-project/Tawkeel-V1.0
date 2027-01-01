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
INVIS_BIDI_CHARS = r"\u200b-\u200f\u061c\ufeff\u202a-\u202e\u2060\u2066-\u2069"
DIACRITIC_CHARS = r"\u064b-\u065f\u0670\u0640"
# Arabic letters EXCLUDING U+0640 (tatweel) so adjacent letter/diacritic
# quantifiers are strictly disjoint (zero exponential ReDoS on tatweel runs).
ARABIC_LETTERS = r"\u0621-\u063f\u0641-\u064a"
_INVISIBLE = re.compile(rf"[{INVIS_BIDI_CHARS}]")
MID_COURT_KW_RAW = (
    r"(?:جنح(?:ات)?|جنايات|عمال(?:ي[ةه]?)?|مدني|اداري|اسره|تجاري|مستانف"
    r"|جزئي[ةه]?|كلي[ةه]?|اقتصادي[ةه]?|نقض|احوال|شرعي|اموال|تنفيذ|قسم|مركز"
    r"|نقط[ةه]|بندر|شرط[ةه]|محكم[ةه]|نياب[ةه]|دائر[ةه]|شخصي[ةه])"
)
_MID_COURT_INVIS_RE = re.compile(rf"[{DIACRITIC_CHARS}{INVIS_BIDI_CHARS}]")
_MID_COURT_STOP_TOKEN_RE = re.compile(
    r"^(?:ل?سنه|عام"
    r"|(?:[وف]?(?:[بلك]?ال|لل|[بلك])?)(?:قانون(?:ين)?|قوانين|ماده|مادتين|مواد"
    r"|قرار(?:ين|ات)?|مرسوم(?:ين)?|مراسيم|لا[ئيي]حه|لوائح|دستور)"
    r"|(?:[وف]?ب?)?(?:رقم(?:ي|ها|ه|هم)?|ارقام)"
    r"|وفقا|طبقا|بموجب|استنادا|بحسب|بشان|حول|ضد|عن|في|علي|الي|مع|عند|بعد|قبل"
    r"|حتي|حيث|لان\w*|تم|كان\w*|كنت|صدر\w*|حكم\w*|رفع\w*|اترفع\w*|فصل\w*|اتفصل\w*"
    r"|شغل\w*|عمل[يه]|راتب\w*|مرتب\w*|حقوق\w*|مقابل|بسبب|بخصوص|طرد\w*|سافر\w*"
    r"|زاد\w*|اتسرق\w*|دفع\w*|اخد\w*"
    r"|و|ولم|ولا|ولن|وقد|وات\w*|وان\w*|واست\w*|وبعد\w*|ومرتب\w*|وراتب\w*|وحق\w*"
    r"|وشغل\w*|وطرد\w*|وسافر\w*|وزاد\w*|ولكن\w*|وكسب\w*|وسرق\w*"
    r"|التمييز|العنصري|الاختلاس|السرقه|النصب|التبديد|الصرف|الصحي|المخالفه"
    r"|الاضراب|الاهمال|التعسفي|النفقه|الطلاق|الخلع|الحضانه|الميراث|التركه"
    r"|الاجر|المعاش|التامين|الرشوه|الضرب|التزوير|القتل|الابتزاز|التهديد"
    r"|التعويض|الامانه|خيانه|التعسف)$"
)
_MID_COURT_NUM_CITIES = (
    r"(?:6|٦)(?={sep}[اأإآٱ]?كتوبر(?!\w))"
    r"|(?:10|١٠)(?={sep}(?:من{sep})?رمضان(?!\w))"
    r"|(?:15|١٥)(?={sep}مايو(?!\w))"
    r"|(?:23|٢٣)(?={sep}يوليو(?!\w))"
)


_DIGIT_ONLY = frozenset({EntityType.PHONE, EntityType.NATIONAL_ID})


def _fold_court_word(word: str) -> str:
    return _MID_COURT_INVIS_RE.sub("", word).translate(_LETTERS)


def build_mid_court_opt(
    sep_req: str,
    mark_opt: str = "",
    *,
    named_group: str | None = None,
    capture: bool = False,
    folded: bool = False,
) -> str:
    """Single source of truth for optional court/place phrases between case
    number and ``لسنة`` across detector_rules.py, filter.py, and normalize.py.

    All adjacent quantifiers are strictly disjoint (``word`` starts and ends
    on an Arabic letter; ``diac_only`` excludes invisible/bidi characters
    matched by ``sep_req``) to guarantee linear O(N) runtime with zero ReDoS.
    """
    if folded:
        kw = rf"(?:ال)?{MID_COURT_KW_RAW}"
        word = rf"[{ARABIC_LETTERS}]+"
        cities = _MID_COURT_NUM_CITIES.format(sep=sep_req)
        stop = r"(?:ل?سنه|عام|رقم|ارقام|قانون|ماده|و)(?!\w)"
        token = rf"(?:{cities}|(?!{stop}){word})"
        body = rf"{sep_req}{kw}(?:{sep_req}{token}){{0,4}}"
        if named_group:
            return rf"(?P<{named_group}>{body})?"
        if capture:
            return rf"({body})?"
        return rf"(?:{body})?"
    else:
        im = rf"[{DIACRITIC_CHARS}{INVIS_BIDI_CHARS}]{{0,3}}"
        al = rf"(?:[اأإآٱ]{im}ل{im})?"

        def _m(s: str) -> str:
            return im.join(s)

        kw = (
            rf"{al}(?:{_m('جنح')}(?:{im}{_m('ات')})?|{_m('جنايات')}"
            rf"|{_m('عمال')}(?:{im}ي{im}[ةه]?)?"
            rf"|{_m('مدني')}|[اأإآٱ]{im}{_m('داري')}"
            rf"|[اأإآٱ]{im}{_m('سر')}{im}[ةه]"
            rf"|{_m('تجاري')}|{_m('مست')}{im}[اأإآٱ]{im}{_m('نف')}"
            rf"|{_m('جزئي')}(?:{im}[ةه])?|{_m('كلي')}(?:{im}[ةه])?"
            rf"|{_m('اقتصادي')}(?:{im}[ةه])?|{_m('نقض')}"
            rf"|[اأإآٱ]{im}{_m('حوال')}|{_m('شرعي')}"
            rf"|[اأإآٱ]{im}{_m('موال')}|{_m('تنفيذ')}"
            rf"|{_m('قسم')}|{_m('مركز')}|{_m('نقط')}{im}[ةه]"
            rf"|{_m('بندر')}|{_m('شرط')}{im}[ةه]"
            rf"|{_m('محكم')}{im}[ةه]|{_m('نياب')}{im}[ةه]"
            rf"|{_m('دائر')}{im}[ةه]|{_m('شخصي')}{im}[ةه])"
        )
        # Disjoint word-boundary separator: require at least one real whitespace
        # character between mid-court words (optional invisibles around it) so
        # invisible characters inside words NEVER create C(N, 4) split partitions.
        invis_opt = rf"[{INVIS_BIDI_CHARS}]{{0,8}}"
        ws_sep = rf"{invis_opt}[ \t\u00a0\r\n]{{1,8}}{invis_opt}"
        # Strictly disjoint alternation: starts and ends on Arabic letters
        # (excluding U+0640 tatweel so tatweel runs stay strictly O(N)).
        word = (
            rf"[{ARABIC_LETTERS}]+(?:[{DIACRITIC_CHARS}{INVIS_BIDI_CHARS}]+"
            rf"[{ARABIC_LETTERS}]+)*"
        )
        cities = (
            rf"(?:6|٦)(?={ws_sep}[اأإآٱ]?{im}{_m('كتوبر')}(?!\w))"
            rf"|(?:10|١٠)(?={ws_sep}(?:{_m('من')}{ws_sep})?{_m('رمضان')}(?!\w))"
            rf"|(?:15|١٥)(?={ws_sep}{_m('مايو')}(?!\w))"
            rf"|(?:23|٢٣)(?={ws_sep}{_m('يوليو')}(?!\w))"
        )
        stop = (
            r"(?:ل?سن[ةه]|عام|رقم|ارقام|أرقام"
            r"|(?:[وف]?(?:[بلك]?ال|لل|[بلك])?)(?:قانون|ماد[ةه]|قرار)|و)(?!\w)"
        )
        # Diacritics ONLY (never invisible/bidi) so adjacent ws_sep is disjoint.
        diac_only = rf"[{DIACRITIC_CHARS}]{{0,3}}"
        token = rf"(?:{cities}|(?!{stop}){word})"
        body = rf"{ws_sep}{kw}{diac_only}(?:{ws_sep}{token}{diac_only}){{0,4}}"
        if named_group:
            return rf"(?P<{named_group}>{body})?"
        if capture:
            return rf"({body})?"
        return rf"(?:{body})?"


def is_valid_mid_court(mid_court: str | None, *, has_l_year: bool = True) -> bool:
    """Fail-closed canonical validator for a matched mid-court phrase.

    Strips invisible/bidi/diacritics/tatweel before validating. Trailing words
    after the court keyword are ONLY accepted with explicit ``لسنة``
    (``has_l_year=True``), eliminating charges and narrative clauses before
    bare ``سنة`` (e.g. ``100 جنح الرشوة سنة 2024``, ``100 عمال وعقدي اتفسخ سنة 2024``).
    """
    if not mid_court:
        return True
    tokens = [_fold_court_word(t) for t in mid_court.split() if _fold_court_word(t)]
    if len(tokens) <= 1:
        return True
    if not has_l_year:
        return False
    trail = tokens[1:]
    for i, tok in enumerate(trail):
        if tok == "من":
            if i + 1 < len(trail) and trail[i + 1] in {"رمضان", "اكتوبر"}:
                continue
            return False
        if _MID_COURT_STOP_TOKEN_RE.match(tok):
            return False
        if tok.isdigit() or any(ch.isdigit() for ch in tok):
            ascii_tok = to_ascii_digits(tok)
            if ascii_tok in {"6", "10", "15", "23"} and i + 1 < len(trail):
                nxt = trail[i + 1]
                if (
                    (ascii_tok == "6" and nxt == "اكتوبر")
                    or (ascii_tok == "10" and nxt in {"من", "رمضان"})
                    or (ascii_tok == "15" and nxt == "مايو")
                    or (ascii_tok == "23" and nxt == "يوليو")
                ):
                    continue
            return False
    return True


_MID_COURT_OPT = build_mid_court_opt(r"\s+", capture=True, folded=True)
_CASE_YEAR_NORM_RE = re.compile(
    rf"^(\d{{1,7}}(?:/\d{{1,7}})?){_MID_COURT_OPT}"
    r"\s*(?:ل?(?:سنه|عام))\s*(\d{2,4})(?:\s*(ق|(?:ال)?قضائيه))?$"
)
_CASE_SLASH_NORM_RE = re.compile(r"^(\d{1,7}(?:/\d{1,7})?)[/\-\u2013\\](\d{1,4})$")
_CASE_Q_OF_NORM_RE = re.compile(
    r"^(\d{1,7})(?:/ق/|\s+of\s+)(\d{4})$",
    re.I,
)
_CASE_COORD_YEAR_NORM_RE = re.compile(
    r"^(\d{1,7}(?:/\d{1,7})?(?:\s*(?:،\s*و|و|،)\s*\d{1,7}(?:/\d{1,7})?)+)"
    r"\s*(?:ل?(?:سنه|عام))\s*(\d{2,4})(?:\s*(ق|(?:ال)?قضائيه))?$"
)
_CASE_COORD_SLASH_NORM_RE = re.compile(
    r"^(\d{1,7}(?:[/\-]\d{1,7})?(?:\s*(?:،\s*و|و|،)\s*\d{1,7}(?:[/\-]\d{1,7})?)+)"
    r"\s*[/\-\u2013\\]\s*(\d{2,4})$"
)
_COORD_SEP_RE = re.compile(r"\s*(،\s*و|[و،])\s*")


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
            num, court, yr, jud = m.groups()
            court_norm = (
                f" {' '.join(court.split())}"
                if court and is_valid_mid_court(court)
                else ""
            )
            if jud:
                return f"{num}{court_norm} لسنه {yr} ق"
            return f"{num}{court_norm} لسنه {yr}"
        m_q_of = _CASE_Q_OF_NORM_RE.match(collapsed)
        if m_q_of is not None:
            num, yr = m_q_of.groups()
            return f"{num} لسنه {yr} ق" if "/ق/" in collapsed else f"{num} لسنه {yr}"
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
            if is_a_year and not is_b_year and len(str(int(b_str))) != 2:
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
