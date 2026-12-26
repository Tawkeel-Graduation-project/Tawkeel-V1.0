"""Saved answers for repeated legal questions (SCRUM-462, SCRUM-691).

A model answer on a CPU takes a long time, and clients ask the same few
questions again and again. ``AnswerCache`` keeps good answers and reuses one
when a new question:

1. contains no detected personal details (name, phone, email, national ID,
   address, or other identifier found by the redaction detector),
2. retrieved exactly the same articles, in the same order, with the same model
   (so a changed corpus or model never serves an old answer), and
3. has the same normalized SHA-256 key hash, or its embedding is at least
   ``similarity`` close to the saved entry's embedding (a rewording).

Only answers whose claims and citations are supported and free of detected
personal details are saved. Entries live in memory and, when ``path`` is set,
in a versioned JSON file so they survive a restart
(``backend/scripts/warm_answer_cache.py`` fills it for the suggested
questions). Neither memory nor the file stores raw question text or who asked
it — only the SHA-256 hash of the normalized question, its embedding, the
law-based answer, and cache metadata (model, source IDs, save timestamp).
Legacy v1 cache files (which stored raw question text) are ignored and removed
at server startup and when the cache is loaded.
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
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from services.llm.redaction.detector import Detector
from services.llm.redaction.detector_rules import RuleBasedDetector
from services.rag.embedder import normalize_for_embedding
from services.rag.schemas import AnswerStatus, GroundedAnswer

logger = logging.getLogger(__name__)

CACHE_SCHEMA_VERSION = 2
DEFAULT_SIMILARITY = 0.95
DEFAULT_MAX_ENTRIES = 500
_PUNCTUATION_RE = re.compile(r"[^\w\s]")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
# Invisible zero-width, bidi control, and BOM characters (often inserted by
# WhatsApp/RTL copy-paste) plus Arabic diacritics and tatweel.
_INVISIBLE_CHARS_RE = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]"
)
_ARABIC_MARKS_RE = re.compile(r"[\u064b-\u065f\u0670\u0640]")
# Explicit self-introductions (matched on Arabic-folded normalized text so
# alef variants, alef-maqsura, harakat, tatweel, and proclitics are covered).
_NAME_TOKEN = r"(?:[^\s،؛؟.!?:/\-–—]{2,}|[^\s،؛؟.!?:/\-–—]\.\s*[^\s،؛؟.!?:/\-–—]{2,})"
_SELF_INTRO_RE = re.compile(
    rf"(?<!\w)(?:"
    rf"(?:[وف]?اسمي(?:\s+هو)?|my\s+name(?:\s+is|['’]s))[\s:،\-/–—]+{_NAME_TOKEN}"
    rf"|الاسم\s*[:\-/–—]\s*{_NAME_TOKEN}"
    rf")",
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
    """Remove zero-width/bidi controls and Arabic harakat/tatweel; fold alef wasla."""
    cleaned = _ARABIC_MARKS_RE.sub("", _INVISIBLE_CHARS_RE.sub("", text))
    return cleaned.replace("\u0671", "ا")


def _valid_embedding(embedding: Sequence[Any]) -> bool:
    return bool(embedding) and all(
        isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
        for x in embedding
    )


def _is_exact_int(value: Any) -> bool:
    return type(value) is int


def contains_personal_data(text: str, detector: Detector | None = None) -> bool:
    """True when the redaction detector or cache guard finds personal details."""
    if not text:
        return False
    active = detector if detector is not None else _DEFAULT_DETECTOR
    if active.detect(text):
        return True
    cleaned = _strip_obfuscation(text)
    if cleaned != text and active.detect(cleaned):
        return True
    if _CACHE_EMAIL_RE.search(cleaned):
        return True
    folded = normalize_for_embedding(cleaned)
    return bool(_SELF_INTRO_RE.search(folded))


def _answer_contains_personal_data(answer: GroundedAnswer, detector: Detector) -> bool:
    for claim in answer.claims:
        if contains_personal_data(claim.text, detector):
            return True
        if any(contains_personal_data(sid, detector) for sid in claim.source_ids):
            return True
    for citation in answer.citations:
        for field in (
            citation.label,
            citation.source_name,
            citation.article_number,
            citation.excerpt,
            citation.url,
        ):
            if field and contains_personal_data(field, detector):
                return True
    if answer.clarification_question and contains_personal_data(
        answer.clarification_question, detector
    ):
        return True
    return False


def _remove_file_quietly(path: Path, label: str) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("%s not removed: %s", label, type(exc).__name__)


def _is_legacy_payload(data: dict[str, Any]) -> bool:
    version = data.get("version")
    if version is None and "entries" in data:
        return True
    return _is_exact_int(version) and version < CACHE_SCHEMA_VERSION


def purge_legacy_answer_cache(path: str | Path | None) -> bool:
    """Delete a pre-SCRUM-691 (v1) cache file and leftover ``.tmp`` if present.

    Safe to call unconditionally on server startup even when caching is
    disabled. Leaves valid current-version and future-version files untouched.
    """
    if not path:
        return False
    target = Path(path)
    legacy_tmp = target.with_suffix(target.suffix + ".tmp")
    if not target.exists():
        if legacy_tmp.exists():
            _remove_file_quietly(legacy_tmp, "Legacy answer cache temp file")
        return False
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return False
    if isinstance(data, dict) and _is_legacy_payload(data):
        _remove_file_quietly(target, "Legacy answer cache")
        _remove_file_quietly(legacy_tmp, "Legacy answer cache temp file")
        logger.info("Answer cache cleared: legacy cache format ignored and removed")
        return True
    return False


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return -1.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else -1.0


def cacheable(answer: GroundedAnswer) -> bool:
    """Only complete, fully supported answers are reused."""
    return (
        answer.status == AnswerStatus.ANSWERED
        and bool(answer.claims)
        and not answer.has_unsupported_claims
    )


class AnswerCache:
    """Thread-safe, PII-free answer store; see the module docstring."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        similarity: float = DEFAULT_SIMILARITY,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        detector: Detector | None = None,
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
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._load()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    @staticmethod
    def _entry_id(key_hash: str, model: str, source_ids: Sequence[str]) -> str:
        return json.dumps([key_hash, model, list(source_ids)], ensure_ascii=False)

    def _remove_legacy_file(self) -> None:
        if self.path is None:
            return
        _remove_file_quietly(self.path, "Legacy answer cache")
        _remove_file_quietly(
            self.path.with_suffix(self.path.suffix + ".tmp"),
            "Legacy answer cache temp file",
        )

    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        dirty = False
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Answer cache payload must be a JSON object")
            version = data.get("version")
            if _is_legacy_payload(data):
                # SCRUM-691: v1 files held raw question text; ignore and clear them.
                self._remove_legacy_file()
                logger.info(
                    "Answer cache cleared: legacy cache format ignored and removed"
                )
                return
            if not (_is_exact_int(version) and version == CACHE_SCHEMA_VERSION):
                # Do not delete newer/unknown schema versions.
                logger.warning("Answer cache ignored: unsupported cache version")
                return
            entries = data.get("entries", [])
            if not isinstance(entries, list):
                raise ValueError("Answer cache entries must be a list")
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
        except Exception as exc:  # a bad file must never stop the chat
            logger.warning("Answer cache not loaded: %s", type(exc).__name__)
            self._entries.clear()
        else:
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

        Questions containing detected personal details are never looked up.
        """
        if contains_personal_data(question, self._detector):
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
        """Save ``answer`` if cacheable, valid, and free of personal details."""
        if not cacheable(answer) or not _valid_embedding(embedding):
            return False
        if contains_personal_data(question, self._detector):
            return False
        if _answer_contains_personal_data(answer, self._detector):
            return False
        key_hash = question_key_hash(question)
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
