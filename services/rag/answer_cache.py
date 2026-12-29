"""Saved answers for fixed suggested legal questions (SCRUM-462, SCRUM-691).

A model answer on a CPU takes a long time, and clients frequently ask the
starter questions shown on the empty chat screen. ``AnswerCache`` caches
answers **only** for our fixed allow-list (``SUGGESTED_QUESTIONS`` by default)
and never saves any arbitrary user-typed question, embedding, or answer:

1. ``store()`` accepts only questions whose normalized SHA-256 hash is in
   ``allowed_questions``, whose answer is fully supported, and whose text and
   answer claims contain no detected personal details.
2. ``lookup()`` skips questions containing detected personal details
   (stripping Unicode ``Cf`` format characters, Arabic diacritics/tatweel, and
   matching explicit introductions alongside the redaction detector; bare
   ``أنا`` checks apply only to ``store()`` so ordinary ``أنا`` questions still
   hit pre-cached starter answers), then
   reuses a pre-cached answer only for the exact same retrieved articles,
   model, and prompt rules when the hash matches or the embedding similarity is
   at least ``similarity``.

Entries live in memory and, when ``path`` is set, in a versioned JSON file
(``backend/scripts/warm_answer_cache.py`` fills it for ``SUGGESTED_QUESTIONS``).
Neither memory nor the file stores raw question text or any user-typed
question, embedding, or answer — only the SHA-256 hash of an allowed fixed
question, its embedding, its law-grounded answer, and cache metadata (model,
source IDs, save timestamp). Pre-SCRUM-691 (v1), damaged/unparseable,
unrecognized, and leftover legacy ``.tmp`` files are removed at server startup
and when the cache is loaded.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from services.llm.redaction.detector import Detector
from services.llm.redaction.detector_rules import RuleBasedDetector
from services.llm.redaction.labels import EntityType
from services.rag.embedder import normalize_for_embedding
from services.rag.schemas import AnswerStatus, GroundedAnswer

logger = logging.getLogger(__name__)

# Same as SUGGESTED_QUESTIONS in frontend/src/lib/chat/types.ts.
# Only these fixed starter questions may be cached at runtime (SCRUM-691).
SUGGESTED_QUESTIONS: tuple[str, ...] = (
    "صاحب الشغل فصلني من غير ما يبلغني قبلها، ليا حق في إيه؟",
    "ليا كام يوم إجازة في السنة؟",
    "ينفع صاحب الشغل يخصم من مرتبي؟",
    "فترة الاختبار في الشغل ممكن تطول قد إيه؟",
)

CACHE_SCHEMA_VERSION = 2
DEFAULT_SIMILARITY = 0.95
DEFAULT_MAX_ENTRIES = 500
_PUNCTUATION_RE = re.compile(r"[^\w\s]")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_ARABIC_MARKS_RE = re.compile(r"[\u064b-\u065f\u0670\u0640]")
_ANSWER_PII_TYPES: frozenset[EntityType] = frozenset(
    {EntityType.PHONE, EntityType.NATIONAL_ID, EntityType.EMAIL}
)
# Arabic idiom "عن طريق" ("by way of / via", including attached proclitics
# such as "وعن طريق") trips the street-name "طريق" rule and can swallow a real
# street address later in the same sentence; neutralize only the idiom first.
_AN_TAREEQ_RE = re.compile(
    r"(?<!\w)"
    r"[وفبل]?ع[\u064b-\u065f\u0670\u0640]*ن\s+"
    r"ط[\u064b-\u065f\u0670\u0640]*ر[\u064b-\u065f\u0670\u0640]*"
    r"ي[\u064b-\u065f\u0670\u0640]*ق(?=\s|$)"
)

# Explicit self-introductions (matched on Arabic-folded, Cf-stripped text so
# alef variants, alef-maqsura, harakat, tatweel, and proclitics are covered).
_NAME_TOKEN = r"(?:[^\s،؛؟.!?:/\-–—]{2,}|[^\s،؛؟.!?:/\-–—]\.\s*[^\s،؛؟.!?:/\-–—]{2,})"
_AR_NON_NAME_FIRST = (
    r"موظف|موظفه|عامل|عامله|شغال|شغاله|ساكن|ساكنه|مقيم|مقيمه|"
    r"عايز|عايزه|عاوز|عاوزه|محتاج|محتاجه|عندي|معايا|كنت|بقالي|اتفصلت|اتطردت|"
    r"اتظلمت|اشتغلت|بشتغل|في|من|علي|مش|لا|لسه|مضيت|وقعت|قدمت|"
    r"رفعت|اخدت|خدت|ماخدتش|مخدتش|طالب|طالبه|متزوج|متزوجه|متجوز|متجوزه|حامل|"
    r"مريض|مريضه|محامي|محاميه|صاحب|مدير|مواطن|مواطنه|سائق|مهندس|"
    r"ليا|لي|ينفع|ممكن|هل|عشان|لو|لما|معنديش|ماليش|مليش|بسال|سؤال|سوال|"
    r"استفسار|مطلقه"
)
_AR_NON_NAME_SECOND = (
    r"في|من|علي|عن|مع|ما|مش|لا|هل|ايه|ليه|ازاي|فين|قد|كان|كانت|"
    r"شغال|موظف|عامل|عايز|محتاج|عندي|و|او"
)
_EN_NON_NAME_FIRST = (
    r"a|an|the|not|asking|working|employed|fired|looking|trying|"
    r"having|writing|wondering|from|in|on|at|here|new|currently"
)
_SELF_INTRO_EXPLICIT_RE = re.compile(
    rf"(?<!\w)(?:"
    rf"(?:[وف]?ب?اسمي(?:\s+هو)?|my\s+name(?:\s+is|['’]s))[\s:،\-/–—]+{_NAME_TOKEN}"
    rf"|الاسم[\s:،\-/–—]+(?!التجاري|القانوني|الكامل|الاول){_NAME_TOKEN}"
    rf"|i(?:\s+am|['’]m)\s+(?!(?:{_EN_NON_NAME_FIRST})\b)[A-Za-z]{{2,}}(?:\s+[A-Za-z]{{2,}})?"
    rf")",
    re.IGNORECASE,
)
_SELF_INTRO_ANA_RE = re.compile(
    rf"(?<!\w)و?انا\s+(?!(?:{_AR_NON_NAME_FIRST})\b)[\u0621-\u064a]{{2,}}\s+"
    rf"(?!(?:{_AR_NON_NAME_SECOND})\b)[\u0621-\u064a]{{2,}}",
    re.IGNORECASE,
)
# Sentence-final-safe email check so trailing punctuation ("hala@example.com.")
# never slips past the cache guard independently of detector_rules.py.
_CACHE_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])"
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"(?![A-Za-z0-9_%+-]|\.[A-Za-z0-9])"
)
_DEFAULT_DETECTOR = RuleBasedDetector()


def question_key(question: str) -> str:
    """The question without diacritics, letter variants, punctuation or extra spaces."""
    text = _PUNCTUATION_RE.sub(" ", normalize_for_embedding(question))
    return " ".join(text.split())


def question_key_hash(question: str) -> str:
    """SHA-256 hex digest of ``question_key(question)`` (never stores raw text)."""
    return hashlib.sha256(question_key(question).encode("utf-8")).hexdigest()


def _strip_obfuscation(text: str) -> str:
    """Remove all Unicode Cf format chars (U+061C, U+00AD, ZWSP, LRM, ...) and
    Arabic harakat/tatweel; fold alef wasla."""
    no_cf = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    cleaned = _ARABIC_MARKS_RE.sub("", no_cf)
    return cleaned.replace("\u0671", "ا")


def _is_finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _valid_embedding(embedding: Sequence[Any]) -> bool:
    return bool(embedding) and all(_is_finite_number(x) for x in embedding)


def _is_exact_int(value: Any) -> bool:
    return type(value) is int


def _has_real_detector_hit(text: str, detector: Detector) -> bool:
    """True when ``detector`` finds a non-idiom PII span in ``text``.

    Neutralizes the Arabic idiom ``عن طريق`` ("by way of / via") before
    scanning so ordinary phrases do not trip the ``طريق`` street rule while
    any genuine address later in the same sentence is still caught.
    """
    scrubbed = _AN_TAREEQ_RE.sub("عن عبر", text)
    return bool(detector.detect(scrubbed))


def contains_personal_data(
    text: str,
    detector: Detector | None = None,
    *,
    include_ana_intro: bool = True,
) -> bool:
    """True when the redaction detector or cache guard finds personal details."""
    if not text:
        return False
    active = detector if detector is not None else _DEFAULT_DETECTOR
    if _has_real_detector_hit(text, active):
        return True
    cleaned = _strip_obfuscation(text)
    if cleaned != text and _has_real_detector_hit(cleaned, active):
        return True
    if _CACHE_EMAIL_RE.search(cleaned):
        return True
    folded = normalize_for_embedding(cleaned)
    if _SELF_INTRO_EXPLICIT_RE.search(folded):
        return True
    return include_ana_intro and bool(_SELF_INTRO_ANA_RE.search(folded))


def _has_structured_pii(text: str, detector: Detector) -> bool:
    """True when ``text`` contains a phone number, national ID, or email.

    Starter answers come only from our fixed allow-listed questions and law
    citations, so limiting the answer scan to structured identifiers avoids
    blocking ordinary legal wording such as "العمل الموكل إليه",
    "بأي طريق من طرق الإثبات", or "وعن طريق البريد المسجل".
    """
    if not text:
        return False
    if any(span.entity_type in _ANSWER_PII_TYPES for span in detector.detect(text)):
        return True
    cleaned = _strip_obfuscation(text)
    if cleaned != text and any(
        span.entity_type in _ANSWER_PII_TYPES for span in detector.detect(cleaned)
    ):
        return True
    return bool(_CACHE_EMAIL_RE.search(cleaned))


def _answer_contains_personal_data(answer: GroundedAnswer, detector: Detector) -> bool:
    """Check model-generated claims/clarification for structured PII only."""
    for claim in answer.claims:
        if _has_structured_pii(claim.text, detector):
            return True
    if answer.clarification_question and _has_structured_pii(
        answer.clarification_question, detector
    ):
        return True
    return False


def _remove_file_quietly(path: Path, label: str) -> bool:
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError as exc:
        logger.warning("%s not removed: %s", label, type(exc).__name__)
        return False


def _legacy_tmp_path(target: Path) -> Path:
    return target.with_suffix(target.suffix + ".tmp")


def _is_supported_or_future_payload(data: Any) -> bool:
    """Only dict payloads with exact integer schema versions >= current are kept."""
    if not isinstance(data, dict):
        return False
    version = data.get("version")
    return _is_exact_int(version) and version >= CACHE_SCHEMA_VERSION


def _remove_legacy_tmp(target: Path) -> bool:
    """Best-effort removal of the fixed-name v1 ``.tmp`` file (never raises)."""
    try:
        legacy_tmp = _legacy_tmp_path(target)
        if legacy_tmp.exists():
            legacy_tmp.unlink(missing_ok=True)
            return True
    except (OSError, ValueError) as exc:
        logger.warning("Legacy answer cache temp purge skipped: %s", type(exc).__name__)
    return False


def purge_legacy_answer_cache(path: str | Path | None) -> bool:
    """Delete pre-SCRUM-691 (v1), damaged/unparseable, unrecognized cache files,
    and any leftover fixed-name legacy ``.tmp`` file.

    Safe to call unconditionally on server startup even when caching is
    disabled, misconfigured, or unreadable (never raises ``OSError`` or
    ``ValueError``). Leaves valid current-version and future-version files
    untouched.
    """
    if not path:
        return False
    target = Path(path)
    # v2 uses unique NamedTemporaryFile names, so the fixed ".tmp" is always a
    # legacy v1 leftover and is removed independently of the main file.
    purged = _remove_legacy_tmp(target)
    try:
        if not target.exists():
            return purged
        raw_bytes = target.read_bytes()
    except OSError as exc:
        logger.warning("Legacy answer cache purge skipped: %s", type(exc).__name__)
        return purged

    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        # A damaged/truncated cache file (including mid-UTF-8 Arabic bytes or
        # deeply nested JSON) may hold v1 raw questions; delete it cleanly
        # without blocking startup.
        removed = _remove_file_quietly(target, "Damaged answer cache")
        if removed:
            logger.info(
                "Answer cache cleared: unreadable cache file removed (%s)",
                type(exc).__name__,
            )
        return removed or purged

    if not isinstance(data, dict) or not _is_supported_or_future_payload(data):
        removed = _remove_file_quietly(target, "Legacy answer cache")
        if removed:
            logger.info("Answer cache cleared: legacy cache format ignored and removed")
        return removed or purged
    return purged


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return -1.0
    if any(
        isinstance(x, bool) or isinstance(y, bool) for x, y in zip(a, b, strict=True)
    ):
        return -1.0
    try:
        dot = sum(x * y for x, y in zip(a, b, strict=True))
        norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
        return (
            dot / norm if norm and math.isfinite(dot) and math.isfinite(norm) else -1.0
        )
    except (OverflowError, TypeError, ValueError):
        return -1.0


def cacheable(answer: GroundedAnswer) -> bool:
    """Only complete, fully supported answers are reused."""
    return (
        answer.status == AnswerStatus.ANSWERED
        and bool(answer.claims)
        and not answer.has_unsupported_claims
    )


class AnswerCache:
    """Thread-safe, allow-listed, PII-free answer store; see the module docstring."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        similarity: float = DEFAULT_SIMILARITY,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        detector: Detector | None = None,
        allowed_questions: Sequence[str] | None = None,
    ) -> None:
        if not 0.0 < similarity <= 1.0:
            raise ValueError("similarity must be in (0, 1]")
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self.path = Path(path) if path else None
        self.similarity = similarity
        self.max_entries = max_entries
        self._detector: Detector = (
            detector if detector is not None else _DEFAULT_DETECTOR
        )
        # Fail-closed default (SCRUM-691 Option B): only our fixed starter
        # questions may ever be stored in memory or on disk.
        allow_list = (
            SUGGESTED_QUESTIONS if allowed_questions is None else allowed_questions
        )
        self._allowed_hashes: frozenset[str] = frozenset(
            question_key_hash(q) for q in allow_list
        )
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._load()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    @staticmethod
    def _entry_id(key_hash: str, model: str, source_ids: Sequence[str]) -> str:
        return json.dumps([key_hash, model, list(source_ids)], ensure_ascii=False)

    def _load(self) -> None:
        if self.path is None:
            return
        _remove_legacy_tmp(self.path)
        try:
            if not self.path.exists():
                return
            raw_bytes = self.path.read_bytes()
        except OSError as exc:
            logger.warning("Answer cache not loaded: %s", type(exc).__name__)
            return

        dirty = False
        try:
            data = json.loads(raw_bytes.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            logger.warning("Answer cache not loaded: %s", type(exc).__name__)
            _remove_file_quietly(self.path, "Damaged answer cache")
            return

        if not isinstance(data, dict) or not _is_supported_or_future_payload(data):
            if _remove_file_quietly(self.path, "Legacy answer cache"):
                logger.info(
                    "Answer cache cleared: legacy cache format ignored and removed"
                )
            return

        version = data.get("version")
        if not (_is_exact_int(version) and version == CACHE_SCHEMA_VERSION):
            # Do not delete or overwrite newer integer schema versions.
            logger.warning("Answer cache ignored: unsupported cache version")
            self.path = None
            return

        entries = data.get("entries", [])
        if not isinstance(entries, list):
            _remove_file_quietly(self.path, "Damaged answer cache")
            logger.warning("Answer cache not loaded: ValueError")
            return

        if len(entries) > self.max_entries:
            dirty = True
        for entry in entries[-self.max_entries :]:
            if not isinstance(entry, dict) or "key" in entry:
                dirty = True
                continue
            key_hash = entry.get("key_hash")
            model = entry.get("model")
            source_ids = entry.get("source_ids")
            embedding = entry.get("embedding")
            saved_at = entry.get("saved_at", 0)
            if (
                not isinstance(key_hash, str)
                or not _SHA256_HEX_RE.fullmatch(key_hash)
                or key_hash not in self._allowed_hashes
                or not isinstance(model, str)
                or not isinstance(source_ids, list)
                or not all(isinstance(s, str) for s in source_ids)
                or not isinstance(embedding, list)
                or not _valid_embedding(embedding)
                or not _is_exact_int(saved_at)
            ):
                dirty = True
                continue
            try:
                answer = GroundedAnswer.model_validate(entry["answer"])
            except (KeyError, ValidationError):
                dirty = True
                continue
            if not cacheable(answer) or _answer_contains_personal_data(
                answer, self._detector
            ):
                dirty = True
                continue
            entry_id = self._entry_id(key_hash, model, source_ids)
            self._entries[entry_id] = {
                "key_hash": key_hash,
                "model": model,
                "source_ids": source_ids,
                "embedding": [round(float(x), 6) for x in embedding],
                "answer": answer.model_dump(mode="json"),
                "saved_at": saved_at,
            }

        if dirty:
            if self._entries:
                self._save()
            else:
                _remove_file_quietly(self.path, "Invalid answer cache")
        logger.info("Answer cache loaded: %d answers", len(self._entries))

    def _save(self) -> None:
        if self.path is None:
            return
        tmp_path: Path | None = None
        try:
            if os.name != "nt":
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            serialized = json.dumps(
                {
                    "version": CACHE_SCHEMA_VERSION,
                    "entries": list(self._entries.values()),
                },
                ensure_ascii=False,
                allow_nan=False,
            )
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_path = Path(handle.name)
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
            tmp_path = None
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("Answer cache not saved: %s", type(exc).__name__)
            if tmp_path is not None:
                _remove_file_quietly(tmp_path, "Answer cache temp file")

    def lookup(
        self,
        question: str,
        embedding: Sequence[float],
        source_ids: Sequence[str],
        model: str,
    ) -> GroundedAnswer | None:
        """A saved answer for this question and these exact sources, or None.

        Questions containing detected personal details (excluding the bare
        ``أنا`` heuristic, since the allow-list already controls storage) are
        never looked up.
        """
        if contains_personal_data(question, self._detector, include_ana_intro=False):
            return None
        key_hash = question_key_hash(question)
        ids = [str(i) for i in source_ids]
        with self._lock:
            best: dict[str, Any] | None = None
            best_score = -1.0
            for entry in reversed(self._entries.values()):
                if entry["model"] != model or entry["source_ids"] != ids:
                    continue
                score = (
                    1.0
                    if entry["key_hash"] == key_hash
                    else _cosine(embedding, entry["embedding"])
                )
                if score >= self.similarity and score > best_score:
                    best, best_score = entry, score
            if best is None:
                return None
            self._entries.move_to_end(self._entry_id(best["key_hash"], model, ids))
        return GroundedAnswer.model_validate(best["answer"])

    def store(
        self,
        question: str,
        embedding: Sequence[float],
        source_ids: Sequence[str],
        model: str,
        answer: GroundedAnswer,
    ) -> bool:
        """Save ``answer`` only for an allow-listed fixed question that is
        cacheable, has a valid embedding, and is free of personal details."""
        if not cacheable(answer) or not _valid_embedding(embedding):
            return False
        key_hash = question_key_hash(question)
        if key_hash not in self._allowed_hashes:
            return False
        if contains_personal_data(question, self._detector):
            return False
        if _answer_contains_personal_data(answer, self._detector):
            return False
        ids = [str(i) for i in source_ids]
        entry = {
            "key_hash": key_hash,
            "model": model,
            "source_ids": ids,
            "embedding": [round(float(x), 6) for x in embedding],
            "answer": answer.model_dump(mode="json"),
            "saved_at": int(time.time()),
        }
        with self._lock:
            entry_id = self._entry_id(key_hash, model, ids)
            self._entries[entry_id] = entry
            self._entries.move_to_end(entry_id)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            self._save()
        return True
