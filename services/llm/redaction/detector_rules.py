"""Rule-based PII detector for outbound LLM redaction (SCRUM-483).

Implements ``services.llm.redaction.detector.Detector`` for Egyptian
national IDs, phone numbers, emails, addresses, and named persons.
"""

from __future__ import annotations

import re

from services.llm.redaction.detector import Span
from services.llm.redaction.labels import EntityType
from services.llm.redaction.normalize import to_ascii_digits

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
    r"(?:(?!\b(?:وهاتف|وبريد|ورقم|والرقم|والبريد|والهاتف)\b)[^\n،؛.!?@]){3,60}"
)

_HONORIFIC_PERSON_RE = re.compile(
    r"(?<!\w)"
    r"(?:السيد|السيدة|الأستاذ|الأستاذة|الاستاذ|الاستاذة|أ\.|Mr\.?|Mrs\.?|Ms\.?|Dr\.?)"
    r"(?:\s*/\s*|\s*:\s*|\s+)"
    r"(?P<name>[A-Za-z\u0621-\u064A]{2,}(?:\s+[A-Za-z\u0621-\u064A]{2,}){0,3})"
)

_ROLE_PERSON_RE = re.compile(
    r"(?<!\w)"
    r"(?:اسم\s+الموكل|الموكل|المدعى\s+عليه|المدعي\s+عليه"
    r"|المدعي\s+بالحق\s+المدني|المدعي|المتهم|الشاهد|المحامي)"
    r"(?:\s*/\s*|\s*:\s*|\s+)"
    r"(?P<name>[A-Za-z\u0621-\u064A]{2,}(?:\s+[A-Za-z\u0621-\u064A]{2,}){0,3})"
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


def _trim_person_name(
    raw_name: str, base_start: int, *, after_role: bool = False
) -> tuple[int, int, str] | None:
    """Stop name capture at non-name Arabic stopwords; allow 1+ word after prefix.

    After a legal role (e.g. المدعي / المتهم / المحامي / الشاهد), reject captures
    whose first word starts with «ال» (such as العام / الأول / الوحيد).
    """
    words = list(re.finditer(r"[A-Za-z\u0621-\u064A]{2,}", raw_name))
    if not words:
        return None
    if after_role and words[0].group(0).startswith("ال"):
        return None
    kept: list[re.Match[str]] = []
    for idx, w in enumerate(words):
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

        for m in _NATIONAL_ID_RE.finditer(norm):
            spans.append(
                Span(
                    entity_type=EntityType.NATIONAL_ID,
                    start=m.start(),
                    end=m.end(),
                    text=text[m.start() : m.end()],
                )
            )

        for m in _PHONE_RE.finditer(norm):
            digits = re.sub(r"\D", "", m.group(0))
            if len(digits) in (10, 11, 12, 13, 14, 15):
                spans.append(
                    Span(
                        entity_type=EntityType.PHONE,
                        start=m.start(),
                        end=m.end(),
                        text=text[m.start() : m.end()],
                    )
                )

        spans.extend(_find_emails(norm, text))

        for m in _ADDRESS_RE.finditer(norm):
            raw = m.group(0).rstrip()
            end = m.start() + len(raw)
            if end > m.start():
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
                    m.group("name"), m.start("name"), after_role=after_role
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
