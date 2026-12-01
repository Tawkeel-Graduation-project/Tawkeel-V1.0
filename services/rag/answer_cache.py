"""Saved answers for repeated legal questions (SCRUM-462).

A model answer on a CPU takes a long time, and clients ask the same few
questions again and again. ``AnswerCache`` keeps good answers and reuses one
when a new question:

1. retrieved exactly the same articles, in the same order, with the same model
   (so a changed corpus or model never serves an old answer), and
2. is the same text after light normalization, or its embedding is at least
   ``similarity`` close to the saved question's (a rewording).

Only answers whose every claim is supported are saved. Entries live in memory
and, when ``path`` is set, in a JSON file so they survive a restart
(``backend/scripts/warm_answer_cache.py`` fills it for the suggested questions).
The file holds questions and law-based answers, never client details: only
the question text is stored, not who asked it.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from services.rag.embedder import normalize_for_embedding
from services.rag.schemas import AnswerStatus, GroundedAnswer

logger = logging.getLogger(__name__)

DEFAULT_SIMILARITY = 0.95
DEFAULT_MAX_ENTRIES = 500
_PUNCTUATION_RE = re.compile(r"[^\w\s]")


def question_key(question: str) -> str:
    """The question without diacritics, letter variants, punctuation or extra spaces."""
    text = _PUNCTUATION_RE.sub(" ", normalize_for_embedding(question))
    return " ".join(text.split())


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
    """Thread-safe answer store; see the module docstring."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        similarity: float = DEFAULT_SIMILARITY,
        max_entries: int = DEFAULT_MAX_ENTRIES,
    ) -> None:
        if not 0.0 < similarity <= 1.0:
            raise ValueError("similarity must be in (0, 1]")
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self.path = Path(path) if path else None
        self.similarity = similarity
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._load()

    def __len__(self) -> int:
        return len(self._entries)

    @staticmethod
    def _entry_id(key: str, model: str, source_ids: Sequence[str]) -> str:
        return json.dumps([key, model, list(source_ids)], ensure_ascii=False)

    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            for entry in data.get("entries", [])[-self.max_entries :]:
                GroundedAnswer.model_validate(entry["answer"])  # skip broken entries
                entry_id = self._entry_id(
                    entry["key"], entry["model"], entry["source_ids"]
                )
                self._entries[entry_id] = entry
        except Exception as exc:  # a bad file must never stop the chat
            logger.warning("Answer cache not loaded: %s", type(exc).__name__)
            self._entries.clear()
        else:
            logger.info("Answer cache loaded: %d answers", len(self._entries))

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(
                    {"entries": list(self._entries.values())}, ensure_ascii=False
                ),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        except OSError as exc:
            logger.warning("Answer cache not saved: %s", type(exc).__name__)

    def lookup(
        self,
        question: str,
        embedding: Sequence[float],
        source_ids: Sequence[str],
        model: str,
    ) -> GroundedAnswer | None:
        """A saved answer for this question and these exact sources, or None."""
        key = question_key(question)
        ids = [str(i) for i in source_ids]
        with self._lock:
            best: dict[str, Any] | None = None
            best_score = -1.0
            for entry in reversed(self._entries.values()):
                if entry["model"] != model or entry["source_ids"] != ids:
                    continue
                score = (
                    1.0
                    if entry["key"] == key
                    else _cosine(embedding, entry["embedding"])
                )
                if score >= self.similarity and score > best_score:
                    best, best_score = entry, score
            if best is None:
                return None
            self._entries.move_to_end(self._entry_id(best["key"], model, ids))
        return GroundedAnswer.model_validate(best["answer"])

    def store(
        self,
        question: str,
        embedding: Sequence[float],
        source_ids: Sequence[str],
        model: str,
        answer: GroundedAnswer,
    ) -> bool:
        """Save ``answer`` if it is ``cacheable``. Returns whether it was saved."""
        if not cacheable(answer):
            return False
        key = question_key(question)
        ids = [str(i) for i in source_ids]
        entry = {
            "key": key,
            "model": model,
            "source_ids": ids,
            "embedding": [round(float(x), 6) for x in embedding],
            "answer": answer.model_dump(mode="json"),
            "saved_at": int(time.time()),
        }
        with self._lock:
            entry_id = self._entry_id(key, model, ids)
            self._entries[entry_id] = entry
            self._entries.move_to_end(entry_id)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            self._save()
        return True
