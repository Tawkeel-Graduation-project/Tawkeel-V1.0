"""Placeholders out, real values back (SCRUM-532, SCRUM-533).

``PlaceholderFilter`` is an ``OutboundFilter`` (``services.llm.outbound``):

- ``prepare`` replaces every identifier in every message (system, user,
  assistant) with its placeholder (``[شخص_1]``). The same value gets the same
  placeholder in every turn of one conversation or case (``scope``); a value
  mapped in an earlier turn is replaced even if the detector misses it now.
- ``restore`` / ``restore_stream`` put the real values back in the reply.
  Small changes by the model are accepted (spaces, Arabic-Indic digits,
  fullwidth or missing brackets). A placeholder the conversation never had
  becomes a neutral word ("الشخص"), so a placeholder is never shown.
- Replies that are JSON (structured output, also streamed) get values
  JSON-escaped inside strings, so a name with ``"``, ``\\`` or a newline
  still parses to exactly that name.

Nothing registers this filter at startup; that is the integration with the
real detector (SCRUM-483)::

    register_outbound_filter(build_placeholder_filter(detector))
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from services.llm.models import LLMMessage
from services.llm.redaction.detector import Detector
from services.llm.redaction.labels import (
    LABELS,
    EntityType,
    entity_for_label,
    fold_label,
    neutral_word,
    placeholder_for,
)
from services.llm.redaction.normalize import (
    INVIS_BIDI_CHARS,
    build_mid_court_opt,
    lookup_key,
    normalize,
    to_ascii_digits,
)
from services.llm.redaction.scope import RedactionScope, current_scope
from services.llm.redaction.store import (
    InMemoryPlaceholderStore,
    PlaceholderStore,
    SqlPlaceholderStore,
    StoredPlaceholder,
)

logger = logging.getLogger(__name__)

# --- what a placeholder looks like in the model's reply ------------------------

_OPENS = "[［【"
_CLOSES = "]］】"
_DIGIT = "[0-9٠-٩۰-۹]"
_HSPACE = " \t\u00a0"
_LETTER_CLASSES = {"ا": "[اأإآٱ]", "ه": "[هة]", "ي": "[يى]"}
_LETTER_VARIANTS = {"ا": "اأإآٱ", "ه": "هة", "ي": "يى"}


_LABEL_MARK_OPT = rf"[\u064b-\u065f\u0670\u0640{INVIS_BIDI_CHARS}]*"
_LABEL_AL_OPT = rf"(?:[اأإآٱ]{_LABEL_MARK_OPT}ل{_LABEL_MARK_OPT})?"
_LABEL_MARKS_SET = frozenset(
    [chr(c) for c in list(range(0x064B, 0x0660)) + [0x0670, 0x0640]]
    + [chr(c) for c in range(0x200B, 0x2010)]
    + ["\u061c", "\ufeff", "\u2060"]
    + [chr(c) for c in range(0x202A, 0x202F)]
    + [chr(c) for c in range(0x2066, 0x206A)]
)
_LABEL_MARKS_NO_TATWEEL = _LABEL_MARKS_SET - {"\u0640"}
# Keep adjacent quantifiers strictly disjoint: _label_part_pattern puts
# _LABEL_MARK_OPT only BETWEEN letters (never after the last letter), so
# _LABEL_SEP_OPT and (?P<sep>...) absorb marks/spaces in one single run (O(N)).
_LABEL_SEP_OPT = rf"[\u064b-\u065f\u0670\u0640 \t\u00a0_{INVIS_BIDI_CHARS}]*"
_PLACEHOLDER_SEP_OPT = rf"[\u064b-\u065f\u0670\u0640 \t\u00a0_\-{INVIS_BIDI_CHARS}]*"


def _label_part_pattern(part: str) -> str:
    body = _LABEL_MARK_OPT.join(
        _LETTER_CLASSES.get(ch, re.escape(ch)) for ch in fold_label(part)
    )
    return _LABEL_AL_OPT + body


_ALL_LABEL_STRINGS = sorted(
    {
        *(entry.label for entry in LABELS.values()),
        "رقم_هاتف",
        "رقم_آيبان",
    },
    key=len,
    reverse=True,
)
_LABEL_RE = "|".join(
    _LABEL_SEP_OPT.join(_label_part_pattern(p) for p in label.split("_"))
    for label in _ALL_LABEL_STRINGS
)
_PLACEHOLDER = re.compile(
    rf"(?:(?P<open>[{re.escape(_OPENS)}])[{_HSPACE}{INVIS_BIDI_CHARS}]*)?"
    rf"(?P<label>{_LABEL_RE})"
    rf"(?P<sep>{_PLACEHOLDER_SEP_OPT})"
    rf"(?P<num>{_DIGIT}{{1,6}})(?!{_DIGIT})"
    rf"(?:[{_HSPACE}{INVIS_BIDI_CHARS}]*(?P<close>[{re.escape(_CLOSES)}]))?"
)
_LABEL_PARTS = [
    [fold_label(p) for p in label.split("_")] for label in _ALL_LABEL_STRINGS
]
_LABEL_STARTS = frozenset(
    ch
    for parts in _LABEL_PARTS
    for ch in (_LETTER_VARIANTS.get(parts[0][0], parts[0][0]) + _LETTER_VARIANTS["ا"])
)
_TAIL = re.compile(
    rf"[{_HSPACE}_ـ\-{INVIS_BIDI_CHARS}]*(?:{_DIGIT}{{1,6}}[{_HSPACE}{INVIS_BIDI_CHARS}]*)?"
)
_MAX_HELD = 64  # never hold back more than this while a placeholder may be split


def _is_word(ch: str | None) -> bool:
    return ch is not None and (ch.isalnum() or ch == "_")


# One attached letter before a word ("وشخص_1", "بـشخص_1") still starts it.
_PROCLITIC = re.compile(r"(?:^|[^\w])[وفبلك]ـ?$")


def _starts_word(before: str) -> bool:
    """``before``: up to 3 characters before the match ("" at the start)."""
    return not _is_word(before[-1:] or None) or bool(_PROCLITIC.search(before))


def _accepted(match: re.Match[str], before: str, after: str | None) -> bool:
    """A match counts unless it has no bracket and isn't a clear ``label_N``."""
    if match.group("open"):
        return True
    if match.group("close"):
        return _starts_word(before)
    sep = match.group("sep")
    sep_clean = "".join(ch for ch in sep if ch not in _LABEL_MARKS_NO_TATWEEL)
    return (
        bool(sep_clean)
        and set(sep_clean) <= {"_", "ـ"}
        and _starts_word(before)
        and not _is_word(after)
    )


def _consume_label(text: str, parts: list[str]) -> int | None:
    """Length of ``text`` taken by the label, -1 if ``text`` ends inside it,
    None if it is not this label. Accepts diacritics between letters and an
    optional leading ``ال`` on each part."""
    i = 0
    n = len(text)
    for k, part in enumerate(parts):
        if k:
            while i < n and (text[i] in _HSPACE + "_" or text[i] in _LABEL_MARKS_SET):
                i += 1
            if i == n:
                return -1
        # Optional leading ال (skip only when it does not collide with the part itself)
        if i < n and fold_label(text[i]) == "ا" and not part.startswith("ا"):
            j = i + 1
            while j < n and text[j] in _LABEL_MARKS_SET:
                j += 1
            if j == n:
                return -1
            if text[j] == "ل":
                j += 1
                while j < n and text[j] in _LABEL_MARKS_SET:
                    j += 1
                if j == n:
                    return -1
                i = j
        elif i < n and fold_label(text[i]) == "ا" and part.startswith("ا"):
            # Could be either the part's own leading "ا" (e.g. "ايبان") or "ال" + "ا"
            # (e.g. "الايبان"). Probe "ال" prefix first if present.
            j = i + 1
            while j < n and text[j] in _LABEL_MARKS_SET:
                j += 1
            if j < n and text[j] == "ل":
                j += 1
                while j < n and text[j] in _LABEL_MARKS_SET:
                    j += 1
                if j == n:
                    return -1
                if fold_label(text[j]) == "ا":
                    i = j
        for ch in part:
            if i == n:
                return -1
            if fold_label(text[i]) != ch:
                return None
            i += 1
            while i < n and text[i] in _LABEL_MARKS_SET:
                i += 1
    return i


def _is_prose_case_placeholder(label: str, sep: str) -> bool:
    """True for space-only Arabic prose like '[رقم القضية 1234]' (neither '_'
    nor tatweel). Shared by ``_defuse`` and ``_drain`` so client-typed prose
    can never become a restore echo oracle."""
    sep_clean = "".join(ch for ch in sep if ch not in _LABEL_MARKS_NO_TATWEEL)
    lbl_clean = "".join(ch for ch in label if ch not in _LABEL_MARKS_NO_TATWEEL)
    return (
        "_" not in sep_clean
        and "_" not in lbl_clean
        and "\u0640" not in sep_clean
        and "\u0640" not in lbl_clean
    )


def _could_continue(tail: str) -> bool:
    """Could ``tail`` (the end of the text so far) still become a placeholder?"""
    rest = tail
    if rest[0] in _OPENS:
        rest = rest[1:].lstrip(_HSPACE + "".join(_LABEL_MARKS_NO_TATWEEL))
        if not rest:
            return True
    for parts in _LABEL_PARTS:
        used = _consume_label(rest, parts)
        if used == -1:
            return True
        if used is not None and _TAIL.fullmatch(rest[used:]):
            return True
    return False


# --- restoring a reply (whole or streamed) -------------------------------------


class _Restorer:
    """Restores text fed in pieces; ``restore`` is one feed plus ``finish``.

    Holds back only a tail that could still become a placeholder. Tracks
    whether the reply is JSON and, if so, whether the text is inside a string.
    """

    def __init__(self, resolve: Callable[[EntityType, int, bool], str]) -> None:
        self._resolve = resolve
        self._buf = ""
        self._mode: str | None = None  # "json" | "text"
        self._in_string = False
        self._escaped = False
        self._before = ""  # the last characters already handled

    def feed(self, piece: str) -> str:
        self._buf += piece
        if self._mode is None:
            self._mode = _reply_mode(self._buf, final=False)
            if self._mode is None:
                return ""
        return self._drain(final=False)

    def finish(self) -> str:
        if self._mode is None:
            self._mode = _reply_mode(self._buf, final=True)
        return self._drain(final=True)

    def _held_from(self, buf: str) -> int:
        for i in range(max(0, len(buf) - _MAX_HELD), len(buf)):
            ch = buf[i]
            if ch in _OPENS or (
                ch in _LABEL_STARTS and _starts_word((self._before + buf[:i])[-3:])
            ):
                if _could_continue(buf[i:]):
                    return i
        return len(buf)

    def _drain(self, *, final: bool) -> str:
        buf = self._buf
        limit = len(buf) if final else self._held_from(buf)
        head = buf[:limit]
        out: list[str] = []
        pos = 0
        for m in _PLACEHOLDER.finditer(head):
            before = (self._before + head[: m.start()])[-3:]
            after = buf[m.end()] if m.end() < len(buf) else None
            if not _accepted(m, before, after):
                continue
            entity = entity_for_label(m.group("label"))
            if entity is None:  # cannot happen: the regex only knows our labels
                continue
            if entity is EntityType.CASE_NUMBER and _is_prose_case_placeholder(
                m.group("label"), m.group("sep")
            ):
                continue
            self._emit(head[pos : m.start()], out)
            number = int(to_ascii_digits(m.group("num")))
            out.append(self._resolve(entity, number, self._json_string()))
            self._escaped = False
            pos = m.end()
        self._emit(head[pos:], out)
        if head:
            self._before = (self._before + head)[-3:]
        self._buf = buf[limit:]
        return "".join(out)

    def _json_string(self) -> bool:
        return self._mode == "json" and self._in_string

    def _emit(self, text: str, out: list[str]) -> None:
        if not text:
            return
        out.append(text)
        if self._mode != "json":
            return
        for ch in text:
            if self._in_string:
                if self._escaped:
                    self._escaped = False
                elif ch == "\\":
                    self._escaped = True
                elif ch == '"':
                    self._in_string = False
            elif ch == '"':
                self._in_string = True


_FENCE = re.compile(r"```[A-Za-z]*[ \t]*\r?\n")
_JSON_AFTER_BRACKET = re.compile(r'[\s{\["\]\-0-9tfn]')


def _reply_mode(buf: str, *, final: bool) -> str | None:
    """ "json" when the reply is a JSON object/array (fenced or not), else
    "text"; None while the first characters don't tell yet."""
    s = buf.lstrip()
    if s.startswith("```"):
        fence = _FENCE.match(s)
        if fence is None:
            return "text" if final else None
        s = s[fence.end() :].lstrip()
    elif "```".startswith(s) and s and not final:
        return None
    if not s:
        return "text" if final else None
    if s[0] == "{":
        return "json"
    if s[0] == "[":
        rest = s[1:].lstrip()
        if not rest:
            return "text" if final else None
        # "[شخص_1] said ..." is text; '[{"a": 1}]' is JSON.
        return "json" if _JSON_AFTER_BRACKET.match(rest[0]) else "text"
    return "text"


# --- finding values already mapped ---------------------------------------------

_MARKS = "[ً-ٰٟـ]*"
_MARKS_INV = rf"[\u064b-\u065f\u0670\u0640{INVIS_BIDI_CHARS}]*"
_INVISIBLE_OPT = rf"[{INVIS_BIDI_CHARS}]*"
_IBAN_VALUE_HSEP = rf"[ \t\u00a0\u2010-\u2014{INVIS_BIDI_CHARS}.\-]"
_IBAN_VALUE_SEP = rf"{_IBAN_VALUE_HSEP}*(?:(?:\r?\n|\\r?\\n){_IBAN_VALUE_HSEP}*)?"
_DIGIT_ONLY = (EntityType.PHONE, EntityType.NATIONAL_ID)


def _digit_class(d: str) -> str:
    n = int(d)
    return f"[{d}{chr(0x0660 + n)}{chr(0x06F0 + n)}]"


def _char_pattern(ch: str) -> str:
    if ch == " ":
        # A space, newline, or the JSON escape of one (the value went out
        # once inside a JSON reply and comes back in a repair prompt).
        return rf"(?:\s|\\[nrt]|[{INVIS_BIDI_CHARS}])+"
    if ch == '"':
        return r'\\?"'
    if ch == "\\":
        return r"\\{1,2}"
    if ch in "0123456789":
        return _digit_class(ch)
    return _LETTER_CLASSES.get(ch, re.escape(ch))


_NORM_CASE_YEAR_RE = re.compile(r"^(\d{1,7}(?:/\d{1,7})?) لسنه (\d{2,4})(?: (ق))?$")
_CASE_HSEP_OPT = rf"[ \t\u00a0{INVIS_BIDI_CHARS}]{{0,16}}"
_CASE_HSEP_REQ = rf"[ \t\u00a0{INVIS_BIDI_CHARS}]{{1,16}}"
_CASE_SEP_OPT = rf"{_CASE_HSEP_OPT}(?:(?:\r?\n|\\r?\\n|\\t){_CASE_HSEP_OPT})?"
_CASE_SEP_REQ = (
    rf"(?:{_CASE_HSEP_REQ}(?:(?:\r?\n|\\r?\\n|\\t){_CASE_HSEP_OPT})?"
    rf"|(?:\r?\n|\\r?\\n|\\t){_CASE_HSEP_OPT})"
)
_CASE_DIGIT_CORE = (
    rf"(?:\({_CASE_HSEP_OPT}(?:{_DIGIT}){{1,7}}{_CASE_HSEP_OPT}\)"
    rf"|\[{_CASE_HSEP_OPT}(?:{_DIGIT}){{1,7}}{_CASE_HSEP_OPT}\]"
    rf"|(?:{_DIGIT}){{1,7}})"
)
_CASE_MID_COURT_OPT = build_mid_court_opt(_CASE_SEP_REQ, _MARKS_INV)
_CASE_YEAR_WORD_PAT = (
    rf"(?:ل{_MARKS_INV})?"
    rf"(?:س{_MARKS_INV}ن{_MARKS_INV}[ةه]|ع{_MARKS_INV}ا{_MARKS_INV}م){_MARKS_INV}"
)
_YEAR_WORD_IN_MATCH_RE = re.compile(_CASE_YEAR_WORD_PAT)
_CASE_JUDICIAL_PAT = (
    rf"(?:ق|(?:ال)?ق{_MARKS}ض{_MARKS}ا{_MARKS}ئ{_MARKS}ي{_MARKS}[ةه])(?!\w)"
)
# Single-pass O(N) scanner for stored CASE_NUMBER values (no repeating coord prefix;
# coordinated leading members are walked backward in Python in O(K)).
_CASE_SLASH_SEP = rf"{_CASE_SEP_OPT}(?:/|\-|\u2013|\\{{1,2}}){_CASE_SEP_OPT}"
_CASE_NUM_PART = (
    rf"{_CASE_DIGIT_CORE}(?:{_CASE_HSEP_OPT}/{_CASE_HSEP_OPT}(?:{_DIGIT}){{1,7}})?"
)
_CASE_YEAR_TAIL_RE = re.compile(
    rf"{_CASE_MID_COURT_OPT}({_CASE_SEP_OPT}{_CASE_YEAR_WORD_PAT}{_CASE_SEP_OPT}"
    rf"(?:(?:{_DIGIT}){{1,3}}{_CASE_HSEP_OPT}{_CASE_JUDICIAL_PAT}|(?:{_DIGIT}){{2,4}}))$"
)
_CASE_SLASH_TAIL_RE = re.compile(rf"({_CASE_SLASH_SEP}(?:{_DIGIT}){{2,4}})$")
_CASE_PREV_COORD_NUM_RE = re.compile(
    rf"(?<!{_DIGIT})({_CASE_NUM_PART}{_CASE_MID_COURT_OPT})"
    rf"{_CASE_SEP_OPT}(?:،{_CASE_SEP_OPT}و|و|،){_CASE_HSEP_OPT}$"
)
_STORED_CASE_SCAN_RE = re.compile(
    rf"(?<!{_DIGIT})"
    rf"(?:{_CASE_NUM_PART}{_CASE_MID_COURT_OPT}"
    rf"{_CASE_SEP_OPT}{_CASE_YEAR_WORD_PAT}{_CASE_SEP_OPT}"
    rf"(?:(?:{_DIGIT}){{1,3}}{_CASE_HSEP_OPT}{_CASE_JUDICIAL_PAT}|(?:{_DIGIT}){{2,4}}(?!{_DIGIT}))"
    rf"|{_CASE_NUM_PART}{_CASE_SLASH_SEP}(?:{_DIGIT}){{2,4}}(?!{_DIGIT})"
    rf"|(?:{_DIGIT}){{4}}{_CASE_SLASH_SEP}{_CASE_DIGIT_CORE}(?!{_DIGIT}))"
)
_COORD_CASE_MEMBER_PAT = rf"\d{{1,7}}(?:\s*/\s*\d{{1,7}})?{_CASE_MID_COURT_OPT}"
_COORD_CASE_SPLIT_RE = re.compile(
    rf"^({_COORD_CASE_MEMBER_PAT}(?:\s*(?:،\s*و|و|،)\s*{_COORD_CASE_MEMBER_PAT})+)"
    rf"\s*((?:ل{_MARKS})?(?:س{_MARKS}ن{_MARKS}[ةه]|ع{_MARKS}ا{_MARKS}م)"
    rf"{_MARKS}\s*\d{{2,4}}(?:\s*(?:ق|(?:ال)?قضائيه|(?:ال)?قضائية))?)$"
)
_COORD_CASE_SLASH_SPLIT_RE = re.compile(
    r"^(\d{1,7}(?:\s*[/\-]\s*\d{1,7})?(?:\s*(?:،\s*و|و|،)\s*\d{1,7}(?:\s*[/\-]\s*\d{1,7})?)+)"
    r"\s*([/\-\u2013\\])\s*(\d{2,4})$"
)
_NORM_COORD_CASE_YEAR_RE = re.compile(
    r"^(\d{1,7}(?:/\d{1,7})?(?:(?: و |، و |، )\d{1,7}(?:/\d{1,7})?)+)"
    r" لسنه (\d{2,4})(?: (ق))?$"
)


def _expand_coordinated_case_numbers(value: str) -> list[str]:
    """Expand '100 و 200 لسنة 2024' or '100 و 200/2024' into individual members."""
    cleaned = re.sub(rf"[{INVIS_BIDI_CHARS}]+", "", value)
    compact = " ".join(cleaned.split())
    m = _COORD_CASE_SPLIT_RE.match(compact)
    if m is not None:
        nums_raw, year_tail = m.groups()
        nums = [
            re.sub(r"\s*/\s*", "/", n.strip())
            for n in re.split(r"(?:\s*(?:،\s*و|و|،)\s*)(?=\d)", nums_raw)
            if n.strip()
        ]
        return [f"{n} {year_tail}" for n in nums] if len(nums) >= 2 else []
    m_sl = _COORD_CASE_SLASH_SPLIT_RE.match(compact)
    if m_sl is not None:
        nums_raw, sep, yr = m_sl.groups()
        nums = [
            re.sub(r"\s*/\s*", "/", n.strip())
            for n in re.split(r"(?:\s*(?:،\s*و|و|،)\s*)(?=\d)", nums_raw)
            if n.strip()
        ]
        return [f"{n}{sep}{yr}" for n in nums] if len(nums) >= 2 else []
    return []


def _value_pattern(entity_type: EntityType, value: str) -> re.Pattern[str] | None:
    norm = normalize(entity_type, value)
    if not norm:
        return None
    if entity_type in _DIGIT_ONLY and norm.isdigit():
        body = rf"[ \t\u00a0{INVIS_BIDI_CHARS}\-]*".join(_digit_class(d) for d in norm)
        return re.compile(rf"(?<!{_DIGIT}){body}(?!{_DIGIT})")
    if entity_type is EntityType.IBAN:
        body = _IBAN_VALUE_SEP.join(_char_pattern(ch) for ch in norm)
        if norm.startswith("EG"):
            return re.compile(rf"(?<!{_DIGIT}){body}(?!{_DIGIT})", re.IGNORECASE)
        return re.compile(
            rf"(?<![A-Za-z0-9٠-٩۰-۹]){body}(?![A-Za-z0-9٠-٩۰-۹])",
            re.IGNORECASE,
        )
    if entity_type is EntityType.CASE_NUMBER:
        slash = (
            rf"[ \t\u00a0{INVIS_BIDI_CHARS}]*"
            r"(?:/|\-|\u2013|\\{1,2})"
            rf"[ \t\u00a0{INVIS_BIDI_CHARS}]*"
        )
        m_cy = _NORM_CASE_YEAR_RE.match(norm)
        if m_cy is not None:
            num_part, yr_part, jud_part = m_cy.groups()
            num_pat = "".join(
                slash if ch == "/" else _digit_class(ch) for ch in num_part
            )
            yr_pat = "".join(_digit_class(ch) for ch in yr_part)
            start = r"(?<![\d/])" if "/" in num_part else r"(?<!\d)"
            if jud_part:
                return re.compile(
                    f"{start}{num_pat}{_CASE_HSEP_OPT}{_CASE_YEAR_WORD_PAT}"
                    f"{_CASE_HSEP_OPT}{yr_pat}{_CASE_HSEP_OPT}{_CASE_JUDICIAL_PAT}"
                )
            year_branch = (
                f"{start}{num_pat}{_CASE_HSEP_OPT}{_CASE_YEAR_WORD_PAT}"
                f"{_CASE_HSEP_OPT}{yr_pat}(?!\\d)"
            )
            if "/" not in num_part and len(yr_part) in (2, 4):
                s_start = r"(?<![\d/])"
                s_end = rf"(?!\d)(?!{_CASE_HSEP_OPT}[/\-\u2013\\]\d)"
                slash_branch = f"{s_start}{num_pat}{slash}{yr_pat}{s_end}"
                is_yr_4 = len(yr_part) == 4 and 1900 <= int(yr_part) <= 2099
                is_num_yr_4 = len(num_part) == 4 and 1900 <= int(num_part) <= 2099
                if is_yr_4 and not is_num_yr_4:
                    rtl_num_pat = (
                        f"0?{_digit_class(num_part)}" if len(num_part) == 1 else num_pat
                    )
                    rtl_branch = f"{s_start}{yr_pat}{slash}{rtl_num_pat}{s_end}"
                    return re.compile(f"(?:{year_branch}|{slash_branch}|{rtl_branch})")
                return re.compile(f"(?:{year_branch}|{slash_branch})")
            return re.compile(year_branch)
        m_coord = _NORM_COORD_CASE_YEAR_RE.match(norm)
        if m_coord is not None:
            nums_part, yr_part, jud_part = m_coord.groups()
            nums_pat = re.sub(
                r"(?: و |، )",
                lambda sm: (
                    f"{_CASE_HSEP_OPT}و{_CASE_HSEP_OPT}"
                    if "و" in sm.group(0)
                    else f"{_CASE_HSEP_OPT}،{_CASE_HSEP_OPT}"
                ),
                "".join(
                    slash if ch == "/" else (_digit_class(ch) if ch.isdigit() else ch)
                    for ch in nums_part
                ),
            )
            yr_pat = "".join(_digit_class(ch) for ch in yr_part)
            tail = f"{_CASE_HSEP_OPT}{_CASE_JUDICIAL_PAT}" if jud_part else r"(?!\d)"
            year_coord = (
                rf"(?<![\d/]){nums_pat}{_CASE_HSEP_OPT}{_CASE_YEAR_WORD_PAT}"
                rf"{_CASE_HSEP_OPT}{yr_pat}{tail}"
            )
            if jud_part:
                return re.compile(year_coord)
            slash_coord = rf"(?<![\d/]){nums_pat}{slash}{yr_pat}(?!\d)"
            return re.compile(f"(?:{year_coord}|{slash_coord})")
        # Keep adjacent quantifiers strictly disjoint (no _INVISIBLE_OPT next to
        # " " or "/", which already absorb invisible chars) to prevent ReDoS.
        pieces: list[str] = []
        last_idx = len(norm) - 1
        for i, ch in enumerate(norm):
            pieces.append(slash if ch == "/" else _char_pattern(ch))
            if ch in (" ", "/"):
                continue
            pieces.append(_MARKS)
            if i < last_idx and norm[i + 1] not in (" ", "/"):
                pieces.append(_INVISIBLE_OPT)
        body = "".join(pieces)
        if "/" in norm:
            parts = [p.strip() for p in norm.split("/")]
            could_be_month_year = (
                len(parts) == 2
                and parts[0].isdigit()
                and parts[1].isdigit()
                and (
                    (1900 <= int(parts[0]) <= 2099 and 1 <= int(parts[1]) <= 12)
                    or (1900 <= int(parts[1]) <= 2099 and 1 <= int(parts[0]) <= 12)
                )
            )
            start = r"(?<![\d/])" if could_be_month_year else r"(?<!\d)"
            end = r"(?![\d/])" if could_be_month_year else r"(?!\d)"
        else:
            start = r"(?<!\d)" if norm[0].isdigit() else r"(?<![^\W_])"
            end = r"(?!\d)" if norm[-1].isdigit() else r"(?![^\W_])"
        return re.compile(start + body + end)
    # Build body with strictly disjoint _MARKS + _INVISIBLE_OPT between
    # non-space characters (never adjacent to " ") so bidi/word-joiner chars
    # inside words match cleanly in linear O(N) time.
    pieces = []
    last_i = len(norm) - 1
    for i, ch in enumerate(norm):
        pieces.append(_char_pattern(ch))
        if ch == " ":
            continue
        pieces.append(_MARKS)
        if i < last_i and norm[i + 1] != " ":
            pieces.append(_INVISIBLE_OPT)
    body = "".join(pieces)
    # A word start, also after one attached letter ("وأحمد", "بـأحمد").
    start = (
        r"(?:(?<![^\W_])|(?<=(?<![^\W_])[وفبلك])|(?<=(?<![^\W_])[وفبلك]ـ))"
        if _is_word(norm[0])
        else ""
    )
    end = r"(?![^\W_])" if _is_word(norm[-1]) else ""
    flags = re.IGNORECASE if entity_type is EntityType.EMAIL else 0
    return re.compile(start + body + end, flags)


# --- the filter -----------------------------------------------------------------


@dataclass(frozen=True)
class _Hit:
    start: int
    end: int
    entity_type: EntityType
    placeholder: str | None  # known already; None: look it up by value
    text: str
    store_value: bool = True


@dataclass
class PlaceholderCall:
    """One redacted model call: ``messages`` to send, and how to restore."""

    messages: list[LLMMessage]
    values: dict[str, str] = field(repr=False)  # placeholder -> real value

    def _resolve(self, entity_type: EntityType, number: int, in_json: bool) -> str:
        value = self.values.get(placeholder_for(entity_type, number))
        if value is None:
            # Logged without any value: the model invented it or it is not ours.
            logger.warning(
                "Model wrote an unknown placeholder (%s #%d); shown as a neutral word",
                entity_type.value,
                number,
            )
            value = neutral_word(entity_type)
        return json.dumps(value, ensure_ascii=False)[1:-1] if in_json else value

    def restore(self, text: str) -> str:
        restorer = _Restorer(self._resolve)
        return restorer.feed(text) + restorer.finish()

    def restore_stream(self, deltas: Iterator[str]) -> Iterator[str]:
        restorer = _Restorer(self._resolve)
        for delta in deltas:
            text = restorer.feed(delta)
            if text:
                yield text
        tail = restorer.finish()
        if tail:
            yield tail


class PlaceholderFilter:
    """``OutboundFilter`` that keeps one mapping per conversation/case."""

    def __init__(self, detector: Detector, store: PlaceholderStore) -> None:
        self._detector = detector
        self._store = store

    def prepare(self, messages: list[LLMMessage]) -> PlaceholderCall:
        scope = current_scope()
        store: PlaceholderStore = self._store
        if scope is None:
            # Still redacted, but nothing is stored: the mapping lives for
            # this one call only.
            logger.warning(
                "LLM call without a redaction scope: placeholders are not kept "
                "(wrap the call in services.llm.redaction.redaction_scope)"
            )
            scope = RedactionScope("conversation", uuid.uuid4())
            store = InMemoryPlaceholderStore()

        known: dict[str, StoredPlaceholder] = {
            row.placeholder: row for row in store.load(scope)
        }
        detected = [
            _non_overlapping(
                [
                    _Hit(
                        s.start,
                        s.end,
                        s.entity_type,
                        None,
                        m.content[s.start : s.end],
                        store_value=s.store_value,
                    )
                    for s in self._detector.detect(m.content)
                    if 0 <= s.start < s.end <= len(m.content)
                ]
            )
            for m in messages
        ]

        # Two-pass resolution so ephemeral store_value=False spans never collide
        # with persistent placeholders assigned later in the same prepare() call:
        # Pass 1 persists all store_value=True hits (and coordinated expansions).
        by_key = {(r.entity_type, r.lookup_key): r.placeholder for r in known.values()}
        by_norm: dict[tuple[EntityType, str], str] = {}
        for r in known.values():
            by_norm[(r.entity_type, normalize(r.entity_type, r.value))] = r.placeholder
            if r.entity_type is EntityType.CASE_NUMBER and not (
                _expand_coordinated_case_numbers(r.value)
            ):
                for ck in _by_norm_case_keys(r.value):
                    by_norm.setdefault((EntityType.CASE_NUMBER, ck), r.placeholder)
        # Detect court-qualified cases sharing the same bare num+year so a later
        # ambiguous bare mention ("القضية 100 لسنة 2024") stays ephemeral and
        # preserves its own surface form instead of polluting the store.
        known_bare_courts: dict[str, set[str]] = {}
        for r in known.values():
            if r.entity_type is EntityType.CASE_NUMBER and not (
                _expand_coordinated_case_numbers(r.value)
            ):
                for ck in _canonical_case_keys(r.value):
                    bare_k = _bare_case_key(ck)
                    if bare_k is not None:
                        known_bare_courts.setdefault(bare_k, set()).add(r.placeholder)
        used_placeholders: set[str] = set(known.keys())
        for hits in detected:
            for hit in hits:
                if not hit.store_value:
                    continue
                if hit.entity_type is EntityType.CASE_NUMBER:
                    cands = _canonical_case_keys(hit.text)
                    if all(_bare_case_key(ck) is None for ck in cands) and any(
                        len(known_bare_courts.get(ck, ())) >= 2 for ck in cands
                    ):
                        continue
                key = lookup_key(hit.entity_type, hit.text)
                norm = normalize(hit.entity_type, hit.text)
                cand_norms = (
                    _by_norm_case_keys(hit.text)
                    if hit.entity_type is EntityType.CASE_NUMBER
                    else [norm]
                )
                existing = by_key.get((hit.entity_type, key))
                if existing is None:
                    for cn in cand_norms:
                        existing = by_norm.get((hit.entity_type, cn))
                        if existing is not None:
                            break
                if (
                    existing is None
                    and hit.entity_type is EntityType.CASE_NUMBER
                    and all(_bare_case_key(ck) is None for ck in cands)
                ):
                    for ck in cands:
                        matches = known_bare_courts.get(ck, ())
                        if len(matches) == 1:
                            existing = next(iter(matches))
                            break
                if existing is not None:
                    by_key[(hit.entity_type, key)] = existing
                else:
                    row = store.get_or_create(scope, hit.entity_type, hit.text, key)
                    known[row.placeholder] = row
                    used_placeholders.add(row.placeholder)
                    by_key[(row.entity_type, row.lookup_key)] = row.placeholder
                    norm_key = (row.entity_type, normalize(row.entity_type, row.value))
                    by_norm[norm_key] = row.placeholder
                    if row.entity_type is EntityType.CASE_NUMBER and not (
                        _expand_coordinated_case_numbers(row.value)
                    ):
                        for ck in _by_norm_case_keys(row.value):
                            by_norm.setdefault(
                                (EntityType.CASE_NUMBER, ck), row.placeholder
                            )
                        for ck in _canonical_case_keys(row.value):
                            bare_k = _bare_case_key(ck)
                            if bare_k is not None:
                                known_bare_courts.setdefault(bare_k, set()).add(
                                    row.placeholder
                                )
                if hit.entity_type is EntityType.CASE_NUMBER:
                    for member in _expand_coordinated_case_numbers(hit.text):
                        m_key = lookup_key(EntityType.CASE_NUMBER, member)
                        m_norm = normalize(EntityType.CASE_NUMBER, member)
                        if (EntityType.CASE_NUMBER, m_key) in by_key or (
                            EntityType.CASE_NUMBER,
                            m_norm,
                        ) in by_norm:
                            continue
                        m_row = store.get_or_create(
                            scope, EntityType.CASE_NUMBER, member, m_key
                        )
                        known[m_row.placeholder] = m_row
                        used_placeholders.add(m_row.placeholder)
                        by_key[(m_row.entity_type, m_row.lookup_key)] = (
                            m_row.placeholder
                        )
                        by_norm[(m_row.entity_type, m_norm)] = m_row.placeholder
                        for ck in _by_norm_case_keys(m_row.value):
                            by_norm.setdefault(
                                (EntityType.CASE_NUMBER, ck), m_row.placeholder
                            )
                        for ck in _canonical_case_keys(m_row.value):
                            bare_k = _bare_case_key(ck)
                            if bare_k is not None:
                                known_bare_courts.setdefault(bare_k, set()).add(
                                    m_row.placeholder
                                )

        # Pass 2 allocates ephemeral placeholders strictly above used_placeholders
        # for store_value=False spans (redacted/restored for this call only).
        ephemeral_values: dict[str, str] = {}
        ephemeral_by_norm: dict[tuple[EntityType, str], str] = {}
        ephemeral_rows: dict[str, StoredPlaceholder] = {}
        next_ephemeral_num: dict[EntityType, int] = {}

        def _alloc_ephemeral(entity_type: EntityType, raw_text: str) -> str:
            n = next_ephemeral_num.get(entity_type, 1)
            while True:
                cand = placeholder_for(entity_type, n)
                n += 1
                if cand not in used_placeholders:
                    used_placeholders.add(cand)
                    next_ephemeral_num[entity_type] = n
                    ephemeral_values[cand] = raw_text
                    return cand

        ambiguous_ephemeral: dict[str, str] = {}

        def _alloc_ambiguous(raw_text: str) -> str:
            surf = " ".join(raw_text.split())
            existing_ph = ambiguous_ephemeral.get(surf)
            if existing_ph is not None:
                return existing_ph
            ph = _alloc_ephemeral(EntityType.CASE_NUMBER, raw_text)
            ambiguous_ephemeral[surf] = ph
            return ph

        resolved_detected: list[list[_Hit]] = []
        for hits in detected:
            resolved_hits: list[_Hit] = []
            for hit in hits:
                if hit.store_value:
                    key_chk = lookup_key(hit.entity_type, hit.text)
                    if (hit.entity_type, key_chk) not in by_key:
                        ph = _alloc_ambiguous(hit.text)
                        resolved_hits.append(
                            _Hit(
                                hit.start,
                                hit.end,
                                hit.entity_type,
                                ph,
                                hit.text,
                                store_value=False,
                            )
                        )
                        continue
                    resolved_hits.append(hit)
                    continue
                key = lookup_key(hit.entity_type, hit.text)
                norm = normalize(hit.entity_type, hit.text)
                cand_norms = (
                    _canonical_case_keys(hit.text)
                    if hit.entity_type is EntityType.CASE_NUMBER
                    else [norm]
                )
                existing = by_key.get((hit.entity_type, key))
                if existing is None:
                    for cn in cand_norms:
                        existing = by_norm.get((hit.entity_type, cn))
                        if existing is not None:
                            break
                ph = (
                    existing
                    or ephemeral_by_norm.get((hit.entity_type, norm))
                    or _alloc_ephemeral(hit.entity_type, hit.text)
                )
                if existing is None:
                    ephemeral_by_norm[(hit.entity_type, norm)] = ph
                    # Match multi-word ephemeral tails again inside this same call
                    # only (e.g. repeated "كفر طهرمس") without persisting to Turn 2.
                    if len(hit.text.split()) >= 2 and ph not in ephemeral_rows:
                        ephemeral_rows[ph] = StoredPlaceholder(
                            placeholder=ph,
                            entity_type=hit.entity_type,
                            value=hit.text,
                            lookup_key=key,
                        )
                resolved_hits.append(
                    _Hit(
                        hit.start,
                        hit.end,
                        hit.entity_type,
                        ph,
                        hit.text,
                        store_value=False,
                    )
                )
            resolved_detected.append(resolved_hits)

        all_rows = (*known.values(), *ephemeral_rows.values())
        case_lookup: dict[str, StoredPlaceholder] = {}
        courtless_case_keys: set[str] = set()
        bare_candidates: dict[str, dict[str, StoredPlaceholder]] = {}
        patterns: list[tuple[StoredPlaceholder, re.Pattern[str]]] = []
        for row in all_rows:
            if row.entity_type is EntityType.CASE_NUMBER:
                is_compound = bool(_expand_coordinated_case_numbers(row.value))
                for key_norm in _canonical_case_keys(row.value):
                    if key_norm not in case_lookup:
                        case_lookup[key_norm] = row
                    if is_compound:
                        continue
                    bare = _bare_case_key(key_norm)
                    if bare is not None:
                        bare_candidates.setdefault(bare, {})[row.placeholder] = row
                    else:
                        courtless_case_keys.add(key_norm)
                # Fallback regex only if the stored value itself would not match
                # the single-pass scanner (e.g. non-standard spacing/format).
                cleaned_val = (
                    row.value.replace("\\r\\n", " ")
                    .replace("\\n", " ")
                    .replace("\\r", " ")
                    .replace("\\t", " ")
                )
                if _STORED_CASE_SCAN_RE.search(cleaned_val) is None:
                    pat = _value_pattern(row.entity_type, row.value)
                    if pat is not None:
                        patterns.append((row, pat))
            else:
                pattern = _value_pattern(row.entity_type, row.value)
                if pattern is not None:
                    patterns.append((row, pattern))
        # Promote unambiguous bare keys (single court case sharing num+year) to
        # case_lookup; keep ambiguous bare keys in ambiguous_case_keys so Turn-2
        # redacts them with an ephemeral verbatim placeholder (no wrong court).
        # Also drop any courtless key from courtless_case_keys if a court-qualified
        # row shares that num+year, so a *different* court-qualified Turn-2 case
        # never silently collapses into the bare row.
        courtless_case_keys.difference_update(bare_candidates.keys())
        ambiguous_case_keys: set[str] = set()
        for bare, rows_by_ph in bare_candidates.items():
            if bare in case_lookup:
                continue
            if len(rows_by_ph) == 1:
                case_lookup[bare] = next(iter(rows_by_ph.values()))
            else:
                ambiguous_case_keys.add(bare)

        redacted = [
            m.model_copy(
                update={
                    "content": _redact(
                        m.content,
                        spans,
                        patterns,
                        by_key,
                        case_lookup=case_lookup,
                        courtless_case_keys=courtless_case_keys,
                        ambiguous_case_keys=ambiguous_case_keys,
                        ephemeral_alloc=_alloc_ambiguous,
                    )
                }
            )
            for m, spans in zip(messages, resolved_detected, strict=True)
        ]
        all_values = {row.placeholder: row.value for row in known.values()}
        all_values.update(ephemeral_values)
        return PlaceholderCall(redacted, all_values)


def _non_overlapping(hits: list[_Hit]) -> list[_Hit]:
    """Where hits overlap the longest wins; in text order (O(k log k))."""
    import bisect

    starts: list[int] = []
    ends: list[int] = []
    chosen: list[_Hit] = []
    for hit in sorted(hits, key=lambda h: (-(h.end - h.start), h.start)):
        idx = bisect.bisect_left(starts, hit.end)
        if idx > 0 and ends[idx - 1] > hit.start:
            continue
        starts.insert(idx, hit.start)
        ends.insert(idx, hit.end)
        chosen.append(hit)
    return sorted(chosen, key=lambda h: h.start)


_CASE_KEY_LZ_RE = re.compile(r"^0*(\d+(?:/\d+)?) لسنه (\d{2,4})( ق)?$")
_CASE_KEY_COURT_RE = re.compile(
    r"^(\d+(?:/\d+)?) (?:(?!و(?:\s|$))[\u0621-\u064a0-9]+\s)+لسنه (\d{2,4})( ق)?$"
)
_CASE_KEY_RTL_RE = re.compile(r"^((?:19|20)\d{2})[/\-\u2013\\]0*([1-9]\d{0,6})$")
_CASE_KEY_YR_YR_RE = re.compile(r"^((?:19|20)\d{2})[/\-\u2013\\]((?:19|20)\d{2})$")


def _bare_case_key(canon_key: str) -> str | None:
    """Return court-stripped ``num لسنه yr`` key if ``canon_key`` has court words."""
    m = _CASE_KEY_COURT_RE.match(canon_key)
    if m is None:
        return None
    num_part, yr_str, jud = m.groups()
    return f"{num_part} لسنه {yr_str}{jud or ''}"


def _by_norm_case_keys(raw_value: str) -> list[str]:
    """Same canonical keys used across Pass 1 and scanner (never contradicting)."""
    return _canonical_case_keys(raw_value)


def _canonical_case_keys(raw_value: str) -> list[str]:
    """Symmetric lookup keys for stored & scanned CASE_NUMBER values."""
    cleaned = (
        raw_value.replace("\\r\\n", " ")
        .replace("\\n", " ")
        .replace("\\r", " ")
        .replace("\\t", " ")
    )
    key = normalize(EntityType.CASE_NUMBER, cleaned)
    if not key:
        return []
    keys = [key]
    m_lz = _CASE_KEY_LZ_RE.match(key)
    if m_lz is not None:
        num_no_lz, yr_str, jud = m_lz.groups()
        if "/" in num_no_lz:
            a, b = num_no_lz.split("/", 1)
            num_no_lz = f"{int(a)}/{int(b)}"
        alt = f"{num_no_lz} لسنه {yr_str}{jud or ''}"
        if alt != key:
            keys.append(alt)
    m_yy = _CASE_KEY_YR_YR_RE.match(key)
    if m_yy is not None:
        a_yr, b_yr = m_yy.groups()
        for alt in (f"{a_yr} لسنه {b_yr}", f"{b_yr} لسنه {a_yr}"):
            if alt not in keys:
                keys.append(alt)
    else:
        m_rtl = _CASE_KEY_RTL_RE.match(key)
        if m_rtl is not None:
            yr_str, n_str = m_rtl.groups()
            if int(yr_str) >= 2000 or len(str(int(n_str))) >= 3:
                alt = f"{int(n_str)} لسنه {yr_str}"
                if alt not in keys:
                    keys.append(alt)
    return keys


def _lookup_stored_case(
    raw_match: str,
    case_lookup: dict[str, StoredPlaceholder],
    *,
    courtless_keys: set[str] | None = None,
) -> StoredPlaceholder | None:
    cand_keys = _canonical_case_keys(raw_match)
    for key in cand_keys:
        row = case_lookup.get(key)
        if row is not None:
            return row
    if courtless_keys:
        for key in cand_keys:
            bare = _bare_case_key(key)
            if bare is not None and bare in courtless_keys:
                return case_lookup[bare]
    return None


def _redact(
    text: str,
    spans: list[_Hit],
    patterns: list[tuple[StoredPlaceholder, re.Pattern[str]]],
    by_key: dict[tuple[EntityType, str], str],
    *,
    case_lookup: dict[str, StoredPlaceholder] | None = None,
    courtless_case_keys: set[str] | None = None,
    ambiguous_case_keys: set[str] | None = None,
    ephemeral_alloc: Callable[[str], str] | None = None,
) -> str:
    from services.llm.redaction.detector_rules import is_stored_case_number_allowed
    from services.llm.redaction.normalize import to_ascii_digits

    hits = list(spans)
    norm_text: str | None = None
    if case_lookup:
        prev_match_end = 0
        for m in _STORED_CASE_SCAN_RE.finditer(text):
            if m.end() <= m.start():
                continue
            m_start, m_end = m.start(), m.end()
            m_text = m.group()
            is_slash = (
                any(sep in m_text for sep in ("/", "-", "\u2013", "\\"))
                and _YEAR_WORD_IN_MATCH_RE.search(m_text) is None
            )
            # Walk backward in Python (strictly O(N) total) over coordinated
            # leading numbers sharing this item's trailing year/slash suffix.
            tail_m = (
                _CASE_SLASH_TAIL_RE.search(m_text)
                if is_slash
                else (_CASE_YEAR_TAIL_RE.search(m_text))
            )
            coord_members: list[tuple[int, int, str]] = []
            head_start = m_start
            if tail_m is not None:
                yr_tail = tail_m.group(1)
                walk_pos = m_start
                while walk_pos > prev_match_end:
                    slice_lo = max(prev_match_end, walk_pos - 64)
                    pm = _CASE_PREV_COORD_NUM_RE.search(text[slice_lo:walk_pos])
                    if pm is None:
                        break
                    tok_start = slice_lo + pm.start(1)
                    tok_end = slice_lo + pm.end(1)
                    coord_members.append((tok_start, tok_end, pm.group(1)))
                    head_start = tok_start
                    walk_pos = tok_start
            prev_match_end = m_end

            def _allowed(s: int, e: int, slash_flag: bool) -> bool:
                nonlocal norm_text
                if norm_text is None:
                    norm_text = to_ascii_digits(text)
                return is_stored_case_number_allowed(
                    text, s, e, is_slash=slash_flag, norm=norm_text
                )

            row = _lookup_stored_case(
                m_text, case_lookup, courtless_keys=courtless_case_keys
            )
            if row is not None and _allowed(m_start, m_end, is_slash):
                hits.append(
                    _Hit(m_start, m_end, row.entity_type, row.placeholder, m_text)
                )
            elif (
                row is None
                and ambiguous_case_keys
                and ephemeral_alloc is not None
                and _allowed(m_start, m_end, is_slash)
                and any(
                    ck in ambiguous_case_keys for ck in _canonical_case_keys(m_text)
                )
            ):
                hits.append(
                    _Hit(
                        m_start,
                        m_end,
                        EntityType.CASE_NUMBER,
                        ephemeral_alloc(m_text),
                        m_text,
                        store_value=False,
                    )
                )
            elif coord_members and _allowed(head_start, m_end, is_slash):
                # Check if the full compound span itself is stored.
                full_row = _lookup_stored_case(
                    text[head_start:m_end],
                    case_lookup,
                    courtless_keys=courtless_case_keys,
                )
                if full_row is not None:
                    hits.append(
                        _Hit(
                            head_start,
                            m_end,
                            full_row.entity_type,
                            full_row.placeholder,
                            text[head_start:m_end],
                        )
                    )
            if coord_members and _allowed(head_start, m_end, is_slash):
                for tok_s, tok_e, tok_txt in coord_members:
                    mem_row = _lookup_stored_case(
                        f"{tok_txt}{yr_tail}",
                        case_lookup,
                        courtless_keys=courtless_case_keys,
                    )
                    if mem_row is not None:
                        hits.append(
                            _Hit(
                                tok_s,
                                tok_e,
                                mem_row.entity_type,
                                mem_row.placeholder,
                                tok_txt,
                            )
                        )
    for row, pattern in patterns:
        is_case = row.entity_type is EntityType.CASE_NUMBER
        for m in pattern.finditer(text):
            if m.end() <= m.start():
                continue
            if is_case:
                if norm_text is None:
                    norm_text = to_ascii_digits(text)
                m_text = m.group()
                # Compute per match (not from row.value) so a stored
                # "3 لسنة 2025" never skips _has_adjacent_slash_date on "15/3/2025".
                is_slash = (
                    any(sep in m_text for sep in ("/", "-", "\u2013", "\\"))
                    and _YEAR_WORD_IN_MATCH_RE.search(m_text) is None
                )
                if not is_stored_case_number_allowed(
                    text, m.start(), m.end(), is_slash=is_slash, norm=norm_text
                ):
                    continue
            hits.append(
                _Hit(m.start(), m.end(), row.entity_type, row.placeholder, m.group())
            )
    chosen = _non_overlapping(hits)

    out: list[str] = []
    pos = 0
    for hit in chosen:
        out.append(_defuse(text[pos : hit.start]))
        out.append(
            hit.placeholder
            or by_key[(hit.entity_type, lookup_key(hit.entity_type, hit.text))]
        )
        pos = hit.end
    out.append(_defuse(text[pos:]))
    return "".join(out)


def _defuse(text: str) -> str:
    """Placeholder-like text the client typed becomes the neutral word, so the
    model never sees a placeholder we did not make."""

    def swap(m: re.Match[str]) -> str:
        before = text[max(0, m.start() - 3) : m.start()]
        after = text[m.end()] if m.end() < len(text) else None
        entity = entity_for_label(m.group("label"))
        if entity is None or not _accepted(m, before, after):
            return m.group()
        # Do not strip ordinary bracketed Arabic prose like "[رقم القضية 1234]"
        # when the multi-word CASE_NUMBER label has no underscore/tatweel.
        if entity is EntityType.CASE_NUMBER and _is_prose_case_placeholder(
            m.group("label"), m.group("sep")
        ):
            return m.group()
        return neutral_word(entity)

    return _PLACEHOLDER.sub(swap, text)


def build_placeholder_filter(
    detector: Detector,
    session_factory: Callable[[], Any] | None = None,
    *,
    store: PlaceholderStore | None = None,
) -> PlaceholderFilter:
    """The filter with the database store (the app's sessions by default)."""
    if store is None:
        if session_factory is None:
            from app.db.session import get_session_factory

            session_factory = get_session_factory()
        store = SqlPlaceholderStore(session_factory)
    return PlaceholderFilter(detector, store)
