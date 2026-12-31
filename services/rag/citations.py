"""Check cited source labels, mark unsupported claims, and attach citations.

Two steps run after the model answers:

1. ``make_source_validator(context)`` is passed to ``generate_structured`` as its
   semantic validator, so unknown or duplicate labels trigger a repair attempt.
   A claim with no labels is *not* rejected here; it is marked instead.
2. ``ground_answer(answer, context)`` marks each claim supported or unsupported
   and attaches citations for the sources that supported claims cite.

A claim is unsupported when it cites no known source, or when it names an
article ("مادة 69", "المادة ١١١", "للمادة (47)") whose number is not the
``article_number`` of any source it cites. «18 مكررا ثالثا» is an article of its
own, not article 18. If the claim also names the law ("المادة 14 من القانون رقم 10
لسنة 2004"), the source must be that article of that law, or its text must name
that same article of that same law. Only the singular forms مادة/ماده are
recognised; dual and plural forms (المادتين، المواد) are not checked.

One stored notice can cover a block of repealed articles («وكل المواد من 54 إلى 80
… ملغاة»). A claim that says one of them is repealed may cite that notice.

The validator also rejects claim text and ``clarification_question`` that are
not Arabic (see ``language_problem``), since that text is shown to the user.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Callable

from services.rag.notes import law_text_and_notes
from services.rag.schemas import (
    AnswerStatus,
    Citation,
    GroundedAnswer,
    GroundedClaim,
    LegalAnswer,
    UnsupportedReason,
)
from services.rag.sources import SourceChunk, SourceContext

logger = logging.getLogger(__name__)

EXCERPT_MAX_CHARS = 300
ELLIPSIS = "…"

# Arabic-Indic (U+0660..U+0669) and Extended Arabic-Indic (U+06F0..U+06F9) digits.
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
# Harakat, superscript alef, and tatweel, which can sit between letters.
_DIACRITICS_RE = re.compile(r"[ً-ْٰـ]")
# «18», «18 مكررا», «18 مكررا ثالثا», «18 مكرر (ثالثا)», «18 مكرر 3», «(18) مكرر»;
# the tanween is already removed. A suffix outside the list below («مكررا (أ)»,
# «مكررا 9») stays in the key, so it never passes for the plain «مكررا».
_BIS_NTH = {"2": "ثاني", "3": "ثالث", "4": "رابع", "5": "خامس"}
_NUMBER = (
    r"(?P<number>\d+)"
    r"(?:\s*[)\]]?\s*(?P<bis>مكرر[اةه]?)\b"
    r"(?:\s*[)\]]?\s*[-/(\[]?\s*(?:"
    r"(?P<nth>ثاني|ثالث|رابع|خامس|سادس|سابع|ثامن|تاسع|عاشر)[اةه]?\b"
    r"|(?P<digit>\d{1,2})(?![\d/])"
    r"|(?<=[(\[])(?P<letter>[ء-ي])\s*(?=[)\]])"
    r"))?)?"
)
_ARTICLE_RE = re.compile(rf"ماد[ةه]\s*(?:رقم\s*)?[(\[]?\s*{_NUMBER}")
_SOURCE_ARTICLE_RE = re.compile(_NUMBER)
# After an article: "من القانون رقم 10 لسنة 2004" (the law's number and year). What
# follows «من» must be the law itself: an article of its executive regulations
# («من اللائحة التنفيذية للقانون رقم …») or of a decision is not the law's. The
# number after «المعدل بالقانون رقم …» is the amending law's, so it doesn't count.
_OF_LAW_RE = re.compile(
    r"\s*[)\]]?\s*من\s+(?:القانون|قانون|(?:ال)?مرسوم\s+بقانون)\b"
    r"(?:(?!لائح|قرار|معدل|مضاف)[^\d.،؛:\n]){0,80}?(\d+)\s*(?:لسنة|/)\s*(\d{4})"
)
# The law's number in a stored source name: «قانون العمل رقم 14 لسنة 2025».
_LAW_NUMBER_RE = re.compile(r"(\d+)\s*(?:لسنة|/)\s*(\d{4})")
# The block a repeal notice covers, in the law files' own wording.
_REPEALED_BLOCK_RE = re.compile(
    r"المواد\s+من\s+(\d+)\s+إلى\s+(\d+)[^.\n]{0,80}?\s+ملغاة\b"
)
# «ملغاة», «ألغيت», «إلغاء», «الغاء» (not «الغاية» or «الغائب»): about a repeal.
_REPEAL_WORD_RE = re.compile(r"ملغ[اىي]|[أإت]لغ[يىا]|الغ(?:اء|اؤ|يت|[يى]\b)")

# Of all letters in a text, at least this share must be Arabic. Latin letters
# are allowed only for short tokens such as source labels ("S1") or law names;
# letters of any other script (CJK, Cyrillic, ...) are always rejected.
# Digits (Western or Arabic-Indic), punctuation, and diacritics are not letters.
MIN_ARABIC_LETTER_RATIO = 0.7


def _letter_script(char: str) -> str:
    """'arabic', 'latin', or 'other' for a letter character."""
    name = unicodedata.name(char, "")
    if name.startswith("ARABIC"):
        return "arabic"
    if name.startswith("LATIN"):
        return "latin"
    return "other"


def language_problem(text: str) -> str | None:
    """Why ``text`` is not acceptable Arabic, or None if it is.

    The reason never quotes the text, so it is safe to send back to the model.
    """
    counts = {"arabic": 0, "latin": 0, "other": 0}
    for char in text:
        if char.isalpha():
            counts[_letter_script(char)] += 1
    if counts["other"]:
        return "contains letters from a non-Arabic script"
    if counts["arabic"] == 0:
        return "contains no Arabic text"
    ratio = counts["arabic"] / (counts["arabic"] + counts["latin"])
    if ratio < MIN_ARABIC_LETTER_RATIO:
        return "is mostly in a non-Arabic language"
    return None


def normalize_digits(text: str) -> str:
    """Replace Arabic-Indic digits with Western digits."""
    return text.translate(_DIGITS)


def _clean(text: str) -> str:
    return normalize_digits(_DIACRITICS_RE.sub("", text))


def _article_key(match: re.Match[str]) -> str:
    """One spelling per article: "069" is "69", «18 مكرراً ثالثاً» is "18 مكرر ثالث"."""
    key = match["number"].lstrip("0") or "0"
    if match["bis"]:
        digit = match["digit"] and match["digit"].lstrip("0")
        suffix = match["nth"] or _BIS_NTH.get(digit, digit) or match["letter"]
        key += " مكرر" + (f" {suffix}" if suffix else "")
    return key


def _law_key(match: re.Match[str]) -> str:
    """«رقم 10 لسنة 2004» is "10/2004"."""
    return f"{int(match[1])}/{match[2]}"


def article_key(number: str) -> str | None:
    """One spelling per article number, or None if the text has no number.

    «المادة ٠٦٩» is "69", and «18 مكررا (ثالثا)» and «18 مكرر 3» are «18 مكرر ثالث».
    ``scripts/eval_retrieval.py`` scores with the same function.
    """
    match = _SOURCE_ARTICLE_RE.search(_clean(number))
    return _article_key(match) if match else None


def _named_articles(text: str) -> set[tuple[str, str | None]]:
    """(article, law) for each مادة/المادة in a text; the law is "10/2004" or None."""
    cleaned = _clean(text)
    named: set[tuple[str, str | None]] = set()
    for match in _ARTICLE_RE.finditer(cleaned):
        law = _OF_LAW_RE.match(cleaned, match.end())
        named.add(
            (_article_key(match), _law_key(law) if law else None),
        )
    return named


def mentioned_articles(text: str) -> set[str]:
    """Article numbers a claim names with مادة/المادة, digits normalized."""
    return {article for article, _law in _named_articles(text)}


def _source_article(chunk: SourceChunk) -> str | None:
    return article_key(chunk.article_number) if chunk.article_number else None


def _source_law(chunk: SourceChunk) -> str | None:
    match = _LAW_NUMBER_RE.search(_clean(chunk.source_name))
    return _law_key(match) if match else None


def _in_repealed_block(article: str, chunk: SourceChunk) -> bool:
    """Whether the chunk is a repeal notice for a block that has this article."""
    return article.isdigit() and any(
        int(m.group(1)) <= int(article) <= int(m.group(2))
        for m in _REPEALED_BLOCK_RE.finditer(_clean(chunk.text))
    )


def _names_wrong_article(text: str, chunks: list[SourceChunk]) -> bool:
    """Whether a claim names an article that its cited sources don't back.

    A source backs its own article, unless the claim names another law. A repeal
    notice also backs its whole block, but only in a claim about the repeal: it
    doesn't say what those articles used to provide. Any other article needs its
    law's name, and a cited text that names the same article of the same law.
    """
    about_repeal = bool(_REPEAL_WORD_RE.search(_clean(text)))

    def backs(chunk: SourceChunk, article: str, law: str | None) -> bool:
        if law and (source_law := _source_law(chunk)) and law != source_law:
            return False
        return article == _source_article(chunk) or (
            about_repeal and _in_repealed_block(article, chunk)
        )

    others = {
        (article, law)
        for article, law in _named_articles(text)
        if not any(backs(chunk, article, law) for chunk in chunks)
    }
    if not others:
        return False
    in_sources = {named for chunk in chunks for named in _named_articles(chunk.text)}
    return any(law is None or (a, law) not in in_sources for a, law in others)


def make_source_validator(
    context: SourceContext,
) -> Callable[[LegalAnswer], list[str]]:
    """Semantic validator for ``generate_structured`` that checks source labels.

    Errors name locations only (never the model's own label or text) and list
    the allowed labels so the model can repair its answer. Claim text and the
    clarification question must be Arabic (``language_problem``).
    """
    allowed = ", ".join(context.labels) or "(none)"

    def validate(answer: LegalAnswer) -> list[str]:
        errors: list[str] = []
        cites_known_source = False
        for i, claim in enumerate(answer.claims):
            problem = language_problem(claim.text)
            if problem:
                errors.append(f"claims.{i}.text: {problem}; write it in Arabic only")
            seen: set[str] = set()
            for j, source_id in enumerate(claim.source_ids):
                location = f"claims.{i}.source_ids.{j}"
                if source_id in seen:
                    errors.append(f"{location}: duplicate source id in this claim")
                    continue
                seen.add(source_id)
                if source_id in context:
                    cites_known_source = True
                else:
                    errors.append(f"{location}: unknown source id; use only: {allowed}")
        if answer.clarification_question is not None:
            problem = language_problem(answer.clarification_question)
            if problem:
                errors.append(
                    f"clarification_question: {problem}; write it in Arabic only"
                )
        if answer.status == AnswerStatus.ANSWERED and not cites_known_source:
            errors.append(
                "claims: an answered answer must cite at least one source "
                "(or use status no_source)"
            )
        return errors

    return validate


def make_excerpt(text: str, max_chars: int = EXCERPT_MAX_CHARS) -> str:
    """Whitespace-collapsed excerpt of at most ``max_chars``, cut between words."""
    collapsed = " ".join(text.split())
    if len(collapsed) <= max_chars:
        return collapsed
    cut = collapsed[: max_chars - len(ELLIPSIS)]
    space = cut.rfind(" ")
    if space > 0:
        cut = cut[:space]
    return cut.rstrip() + ELLIPSIS


def _citation(label: str, chunk: SourceChunk) -> Citation:
    """The card's data: ``excerpt`` is the law's text only, ``notes`` is ours.

    A note can say that a court struck the rule down, so notes are never cut.
    """
    law_text, notes = law_text_and_notes(chunk.text)
    return Citation(
        label=label,
        chunk_id=chunk.chunk_id,
        source_type=chunk.source_type,
        source_name=chunk.source_name,
        article_number=chunk.article_number,
        source_date=chunk.source_date,
        url=chunk.url,
        excerpt=make_excerpt(law_text),
        notes=notes,
    )


def _ground_claim(
    text: str, source_ids: list[str], context: SourceContext
) -> GroundedClaim:
    known = list(dict.fromkeys(sid for sid in source_ids if sid in context))
    if not known:
        return GroundedClaim(
            text=text,
            source_ids=[],
            supported=False,
            unsupported_reason=UnsupportedReason.NO_SOURCE_CITED,
        )
    if _names_wrong_article(text, [context.get(sid) for sid in known]):
        return GroundedClaim(
            text=text,
            source_ids=known,
            supported=False,
            unsupported_reason=UnsupportedReason.ARTICLE_MISMATCH,
        )
    return GroundedClaim(text=text, source_ids=known, supported=True)


def ground_answer(answer: LegalAnswer, context: SourceContext) -> GroundedAnswer:
    """Mark each claim and attach citations for sources behind supported claims.

    ``source_ids`` on a grounded claim keeps only labels found in ``context``,
    de-duplicated in order. An ``answered`` answer with no supported claim is
    downgraded to ``no_source`` with no claims and no citations.
    """
    if answer.status != AnswerStatus.ANSWERED:
        return GroundedAnswer(
            status=answer.status,
            clarification_question=answer.clarification_question,
        )

    claims = [
        _ground_claim(claim.text, claim.source_ids, context) for claim in answer.claims
    ]
    citations: dict[str, Citation] = {}
    for claim in claims:
        if not claim.supported:
            continue
        for label in claim.source_ids:
            if label not in citations:
                citations[label] = _citation(label, context.get(label))

    if not citations:
        logger.info(
            "Answer downgraded to no_source: none of %d claims is supported",
            len(claims),
        )
        return GroundedAnswer(status=AnswerStatus.NO_SOURCE)

    return GroundedAnswer(
        status=AnswerStatus.ANSWERED,
        claims=claims,
        citations=list(citations.values()),
        has_unsupported_claims=any(not claim.supported for claim in claims),
    )
