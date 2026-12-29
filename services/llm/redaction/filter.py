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
    CAR_PLATE_SEP_CLASS,
    CAR_PLATE_STRIP_RE,
    VEHICLE_NOUN_RE_FRAG,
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
_HSPACE = " \t "
_LETTER_CLASSES = {"ا": "[اأإآٱ]", "ه": "[هة]", "ي": "[يى]"}
_LETTER_VARIANTS = {"ا": "اأإآٱ", "ه": "هة", "ي": "يى"}


def _label_part_pattern(part: str) -> str:
    return "".join(_LETTER_CLASSES.get(ch, re.escape(ch)) for ch in fold_label(part))


_LABEL_RE = "|".join(
    r"[ \t _]*".join(_label_part_pattern(p) for p in entry.label.split("_"))
    for entry in sorted(LABELS.values(), key=lambda e: -len(e.label))
)
_PLACEHOLDER = re.compile(
    rf"(?:(?P<open>[{re.escape(_OPENS)}])[{_HSPACE}]*)?"
    rf"(?P<label>{_LABEL_RE})"
    rf"(?P<sep>[{_HSPACE}_ـ\-]*)"
    rf"(?P<num>{_DIGIT}{{1,6}})(?!{_DIGIT})"
    rf"(?:[{_HSPACE}]*(?P<close>[{re.escape(_CLOSES)}]))?"
)
_LABEL_PARTS = [
    [fold_label(p) for p in entry.label.split("_")] for entry in LABELS.values()
]
_LABEL_STARTS = frozenset(
    ch
    for parts in _LABEL_PARTS
    for ch in _LETTER_VARIANTS.get(parts[0][0], parts[0][0])
)
_TAIL = re.compile(rf"[{_HSPACE}_ـ\-]*(?:{_DIGIT}{{1,6}}[{_HSPACE}]*)?")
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
    if match.group("open") or match.group("close"):
        return True
    sep = match.group("sep")
    return (
        bool(sep)
        and set(sep) <= {"_", "ـ"}
        and _starts_word(before)
        and not _is_word(after)
    )


def _consume_label(text: str, parts: list[str]) -> int | None:
    """Length of ``text`` taken by the label, -1 if ``text`` ends inside it,
    None if it is not this label."""
    i = 0
    for k, part in enumerate(parts):
        if k:
            while i < len(text) and text[i] in _HSPACE + "_":
                i += 1
            if i == len(text):
                return -1
        for ch in part:
            if i == len(text):
                return -1
            if fold_label(text[i]) != ch:
                return None
            i += 1
    return i


def _could_continue(tail: str) -> bool:
    """Could ``tail`` (the end of the text so far) still become a placeholder?"""
    rest = tail
    if rest[0] in _OPENS:
        rest = rest[1:].lstrip(_HSPACE)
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
_CAR_PLATE_SEP = rf"(?:{CAR_PLATE_SEP_CLASS}|\\[nrt])*"
_CAR_PLATE_SPLIT_RE = re.compile(r"^([^\d]+)(\d{3,4})$")
_VEHICLE_CUE_BEFORE_RE = re.compile(
    rf"(?<!\w)(?:رقم(?:ها|ه)?|{VEHICLE_NOUN_RE_FRAG})[^.!؟\n؛]{{0,24}}$"
)
_VEHICLE_CUE_AFTER_RE = re.compile(
    r"^[ \t\u00a0]*(?:هي[ \t\u00a0]+)?(?:نمر[ةه]|لوح[ةه]|رقم)[ \t\u00a0]+"
    r"(?:عربيت|سيارت|(?:ال)?عربي[ةه]|(?:ال)?سيار[ةه])"
)
_CURRENCY_AFTER_RE = re.compile(r"^[ \t\u00a0]*(?:جنيه|جنيها|الف|ألف|مليون)(?!\w)")
_PLATE_INV_ANY_RE = re.compile(
    r"[\u200b-\u200f\u061c\ufeff\u202a-\u202e\u2060\u2066-\u2069]"
)
_DIGIT_ONLY = (EntityType.PHONE, EntityType.NATIONAL_ID)


def _digit_class(d: str) -> str:
    n = int(d)
    return f"[{d}{chr(0x0660 + n)}{chr(0x06F0 + n)}]"


def _char_pattern(ch: str) -> str:
    if ch == " ":
        # A space, newline, or the JSON escape of one (the value went out
        # once inside a JSON reply and comes back in a repair prompt).
        return r"(?:\s|\\[nrt])+"
    if ch == '"':
        return r'\\?"'
    if ch == "\\":
        return r"\\{1,2}"
    if ch in "0123456789":
        return _digit_class(ch)
    return _LETTER_CLASSES.get(ch, re.escape(ch))


def _value_pattern(entity_type: EntityType, value: str) -> re.Pattern[str] | None:
    norm = normalize(entity_type, value)
    if not norm:
        return None
    if entity_type in _DIGIT_ONLY and norm.isdigit():
        sep = (
            r"(?:[ \t\r\n\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000"
            r"\u200b-\u200f\u061c\ufeff\-\u2010-\u2014/.)]|\\{1,2}[nrt]){0,8}"
        )
        body = sep.join(_digit_class(d) for d in norm)
        return re.compile(rf"(?<!{_DIGIT}){body}(?!{_DIGIT})")
    if entity_type is EntityType.CAR_PLATE:
        compact = CAR_PLATE_STRIP_RE.sub("", norm)
        if not compact:
            return None
        m_cp = _CAR_PLATE_SPLIT_RE.fullmatch(compact)
        if m_cp is None:
            body = _CAR_PLATE_SEP.join(_char_pattern(ch) for ch in compact) + _MARKS
            start = (
                r"(?:(?<![^\W_])|(?<=(?<![^\W_])[وفبلك])|(?<=(?<![^\W_])[وفبلك]ـ))"
                if _is_word(compact[0])
                else ""
            )
            end = r"(?![^\W_])" if _is_word(compact[-1]) else ""
            return re.compile(start + body + end)
        letters, digits = m_cp.groups()
        digits_pat = _CAR_PLATE_SEP.join(_char_pattern(ch) for ch in digits)
        letters_joined_pat = _CAR_PLATE_SEP.join(_char_pattern(ch) for ch in letters)
        l_start = r"(?:(?<![^\W_])|(?<=(?<![^\W_])[وفبلك])|(?<=(?<![^\W_])[وفبلك]ـ))"
        d_start = rf"(?<!{_DIGIT})"
        branches = [
            f"{l_start}{letters_joined_pat}{_CAR_PLATE_SEP}{digits_pat}(?!{_DIGIT}){_MARKS}",
            f"{d_start}{digits_pat}{_CAR_PLATE_SEP}{letters_joined_pat}(?![^\\W_]){_MARKS}",
        ]
        return re.compile("(?:" + "|".join(branches) + ")")
    if entity_type is EntityType.PERSON and norm == "علي":
        # Never match preposition "على" (alif maqsura) for stored 1-word "علي".
        return re.compile(
            r"(?:(?<![^\W_])|(?<=(?<![^\W_])[وفبلك])|(?<=(?<![^\W_])[وفبلك]ـ))"
            rf"ع{_MARKS}ل{_MARKS}ي{_MARKS}(?![^\W_])"
        )
    body = _MARKS.join(_char_pattern(ch) for ch in norm) + _MARKS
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
                        s.start, s.end, s.entity_type, None, m.content[s.start : s.end]
                    )
                    for s in self._detector.detect(m.content)
                    if 0 <= s.start < s.end <= len(m.content)
                ]
            )
            for m in messages
        ]

        # New values first (numbered in reading order), so every message, in
        # any role, uses one mapping. Match existing rows by normalized value as
        # well as HMAC lookup_key so legacy rows reuse their placeholder.
        by_key = {(r.entity_type, r.lookup_key): r.placeholder for r in known.values()}
        by_norm = {
            (r.entity_type, normalize(r.entity_type, r.value)): r.placeholder
            for r in known.values()
        }
        for hits in detected:
            for hit in hits:
                key = lookup_key(hit.entity_type, hit.text)
                norm = normalize(hit.entity_type, hit.text)
                existing = by_key.get((hit.entity_type, key)) or by_norm.get(
                    (hit.entity_type, norm)
                )
                if existing is not None:
                    by_key[(hit.entity_type, key)] = existing
                else:
                    row = store.get_or_create(scope, hit.entity_type, hit.text, key)
                    known[row.placeholder] = row
                    by_key[(row.entity_type, row.lookup_key)] = row.placeholder
                    norm_key = (row.entity_type, normalize(row.entity_type, row.value))
                    by_norm[norm_key] = row.placeholder

        patterns = [
            (row, pattern)
            for row in known.values()
            if (pattern := _value_pattern(row.entity_type, row.value)) is not None
        ]
        redacted = [
            m.model_copy(
                update={"content": _redact(m.content, spans, patterns, by_key)}
            )
            for m, spans in zip(messages, detected, strict=True)
        ]
        return PlaceholderCall(
            redacted, {row.placeholder: row.value for row in known.values()}
        )


def _non_overlapping(hits: list[_Hit]) -> list[_Hit]:
    """Where hits overlap the longest wins; in text order."""
    chosen: list[_Hit] = []
    for hit in sorted(hits, key=lambda h: (-(h.end - h.start), h.start)):
        if all(hit.end <= c.start or hit.start >= c.end for c in chosen):
            chosen.append(hit)
    return sorted(chosen, key=lambda h: h.start)


_EG_PLATE_LETTERS: frozenset[str] = frozenset("ابجدرسصطعفقكلمنهوي")
_ENGINE_SI_TAIL_RE = re.compile(
    r"^[\s\u200b-\u200f\u0640\.\-]*س[\u0640\u200b-\u200f]*[يى]"
)
_COMMON_AR_PLATE_WORDS: frozenset[str] = frozenset(
    {
        "سلف",
        "سكن",
        "سفر",
        "نفع",
        "منع",
        "قطع",
        "كسر",
        "ملك",
        "هدم",
        "هرب",
        "وصل",
        "امر",
        "صك",
        "قيد",
        "ملف",
        "ورق",
        "كتب",
        "سجن",
        "قتل",
        "سرق",
        "رهن",
        "وقف",
        "هبه",
        "وصي",
        "مهر",
        "بدل",
        "سدس",
        "عشر",
        "مئه",
        "دول",
        "صرف",
        "جمع",
        "فرق",
        "ربح",
        "نقد",
        "نصر",
        "اجل",
        "سلب",
        "منح",
        "رفع",
        "عام",
        "مصر",
        "من",
        "في",
        "عن",
        "مع",
        "علي",
        "الي",
        "قبل",
        "بعد",
        "حول",
        "بين",
        "عند",
        "لدي",
        "فوق",
        "تحت",
        "نحو",
        "دون",
        "بلا",
        "غير",
        "سوي",
        "كل",
        "بعض",
        "نفس",
        "ذات",
        "عقد",
        "رقم",
        "بند",
        "نص",
        "فصل",
        "باب",
        "قسم",
        "سنه",
        "شهر",
        "يوم",
        "اجر",
        "سعر",
        "ثمن",
        "قسط",
        "الف",
        "متر",
        "دور",
        "شقه",
        "برج",
        "نوع",
        "لون",
        "خط",
        "ربع",
        "نصف",
        "فقط",
        "بس",
        "مش",
        "حد",
        "ده",
        "دي",
        "هو",
        "هي",
        "هم",
        "كان",
        "لم",
        "لن",
        "لو",
        "هل",
        "قد",
        "او",
        "لا",
        "ما",
        "تم",
        "بها",
        "له",
        "لها",
        "ومن",
        "وفي",
        "وعن",
        "بن",
        "سن",
        "حق",
        "رد",
        "مد",
        "عد",
        "صف",
        "جد",
        "يد",
        "اب",
        "ام",
        "اخ",
        "عم",
        "خال",
        "عمل",
        "شغل",
        "اسم",
        "بيع",
        "دفع",
        "نقل",
        "جيب",
        "فان",
        "كيا",
        "فضي",
        "بني",
        "بيج",
        "لتر",
        "فئه",
        "غاز",
        "كاش",
        "اول",
        "طن",
        "عده",
        "كم",
        "كيل",
        "حكم",
        "شرط",
        "خاص",
        "اخر",
        "انا",
        "عدد",
        "مده",
        "طلب",
        "طعن",
        "سند",
        "رسم",
        "رفض",
        "صلح",
        "فسخ",
        "كشف",
        "عجز",
        "دين",
        "بيض",
        "سود",
        "حمر",
        "زرق",
        "خضر",
        "صفر",
        "وقت",
        "حين",
        "مدي",
        "اصل",
        "فرع",
        "جزء",
        "عمر",
        "بيت",
        "دار",
        "سوق",
        "محل",
        "بنك",
        "نور",
        "امن",
        "سلم",
        "حرب",
        "عدل",
        "علم",
        "فهم",
        "عقل",
        "روح",
        "جسم",
        "طب",
        "الم",
        "نوم",
        "حلم",
        "صوت",
        "قول",
        "حرف",
        "لفظ",
        "خبر",
        "سر",
        "صدق",
        "وعد",
        "عهد",
        "شرف",
        "عرض",
        "نسب",
        "ولد",
        "بنت",
        "ابن",
        "زوج",
        "اهل",
        "قوم",
        "شعب",
        "وطن",
        "بلد",
        "مدن",
        "قري",
        "عرب",
        "شرق",
        "غرب",
        "جنب",
        "وسط",
        "حجم",
        "قدر",
        "كيف",
        "اين",
        "متي",
        "لما",
        "اذا",
        "اذ",
        "ان",
        "كي",
        "بل",
        "ثم",
        "اما",
        "الا",
        "خلا",
        "عدا",
        "رب",
    }
)


def _is_joined_common_plate_allowed(
    text: str, start: int, end: int, row_value: str
) -> bool:
    """Require a vehicle cue only for stored plates without non-mark
    separators or obfuscation chars whose letters form a real/common Arabic word
    (prevents 'عام 2024', 'مصر 2025', 'من 500' while catching repeated 'أبج 1234')."""
    norm = normalize(EntityType.CAR_PLATE, row_value)
    m_cp = _CAR_PLATE_SPLIT_RE.fullmatch(norm)
    if m_cp is None:
        return True
    letters = m_cp.group(1)
    raw_match = text[start:end]
    # Any invisible/bidi char inside the match signals obfuscation, not prose.
    if _PLATE_INV_ANY_RE.search(raw_match):
        return True
    letter_indices = [
        i
        for i, ch in enumerate(raw_match)
        if ("\u0621" <= ch <= "\u063f")
        or ("\u0641" <= ch <= "\u064a")
        or (ch.isascii() and ch.isalpha())
    ]
    if len(letter_indices) != len(letters):
        return True
    for i in range(len(letter_indices) - 1):
        between = raw_match[letter_indices[i] + 1 : letter_indices[i + 1]]
        if any(
            not ("\u064b" <= c <= "\u065f" or c in ("\u0670", "\u0640"))
            for c in between
        ):
            return True
    if letters == "سي":
        after_tail = text[end : end + 16]
        digits_str = m_cp.group(2)
        is_round_eng = (
            digits_str.isdigit()
            and 1000 <= int(digits_str) <= 6000
            and int(digits_str) % 100 == 0
        )
        if is_round_eng and _ENGINE_SI_TAIL_RE.match(after_tail):
            return False
        return True
    if letters not in _COMMON_AR_PLATE_WORDS and all(
        ch in _EG_PLATE_LETTERS for ch in letters
    ):
        return True
    before = text[max(0, start - 48) : start]
    after = text[end : end + 40]
    if _VEHICLE_CUE_AFTER_RE.search(after):
        return True
    if _VEHICLE_CUE_BEFORE_RE.search(before):
        if _CURRENCY_AFTER_RE.search(after) and re.search(
            r"(?:بعت|اتباعت|دفعت|سعر|ثمن)", before
        ):
            return False
        if letters == "في" and re.search(r"اتباعت|اتفصلت|اشتغلت|اشتريت|بعت", before):
            return False
        return True
    return False


_ALI_PREP_AFTER_RE = re.compile(
    r"^[ \t\u00a0]+(?:(?:سبيل|اساس|أساس|وشك|علم|خلاف|درايه|دراية|ذمه|ذمة|قيد"
    r"|حق|الشركه|الشركة|العقد|العمل|الموقع|النقل|الاجر|الأجر)(?![^\W_]))"
)


def _redact(
    text: str,
    spans: list[_Hit],
    patterns: list[tuple[StoredPlaceholder, re.Pattern[str]]],
    by_key: dict[tuple[EntityType, str], str],
) -> str:
    hits = list(spans)
    for row, pattern in patterns:
        is_plate = row.entity_type is EntityType.CAR_PLATE
        is_ali = (
            row.entity_type is EntityType.PERSON
            and normalize(EntityType.PERSON, row.value) == "علي"
        )
        for m in pattern.finditer(text):
            if m.end() <= m.start():
                continue
            if is_plate and not _is_joined_common_plate_allowed(
                text, m.start(), m.end(), row.value
            ):
                continue
            if is_ali and _ALI_PREP_AFTER_RE.match(text[m.end() : m.end() + 24]):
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
