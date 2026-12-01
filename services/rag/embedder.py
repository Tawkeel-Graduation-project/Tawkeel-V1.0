"""Local embedding model for the legal RAG chain (SCRUM-459).

``OllamaEmbedder`` implements ``services.rag.retrieval.QueryEmbedder`` and
also embeds passages for loading the corpus (SCRUM-460). It calls Ollama's
``/api/embed`` with ``snowflake-arctic-embed2`` by default: the Ollama build of
``Snowflake/snowflake-arctic-embed-l-v2.0``, recommended in
``docs/embedding-model-comparison.md`` (1024 dimensions, cosine).

As in that comparison, queries get the ``"query: "`` prefix and passages none,
and both get the same light Arabic normalization. Changing the model or the
normalization means reloading every passage.
"""

from __future__ import annotations

import asyncio
import json
import re
import urllib.error
import urllib.request
from collections.abc import Sequence

from app.db.vector_store import EMBEDDING_DIMENSIONS, validate_embedding

DEFAULT_EMBEDDING_MODEL = "snowflake-arctic-embed2"
DEFAULT_API_BASE = "http://localhost:11434"
QUERY_PREFIX = "query: "
# How long Ollama keeps the model loaded after a request (no reload per question).
KEEP_ALIVE = "1h"
# Passages per request when loading the corpus.
BATCH_SIZE = 16

_DIACRITICS = re.compile(r"[ً-ْٰـ]")  # tashkeel + tatweel


class EmbeddingError(RuntimeError):
    """The embedding server could not be reached or returned bad vectors."""


def normalize_for_embedding(text: str) -> str:
    """Light Arabic normalization, identical for passages and queries.

    Same rules as ``backend/scripts/embedding_eval/parse_law.py``, so results
    match the model comparison.
    """
    text = _DIACRITICS.sub("", text)
    text = re.sub("[إأآ]", "ا", text)
    text = text.replace("ى", "ي").replace("ة", "ه")
    return re.sub(r"\s+", " ", text).strip()


class OllamaEmbedder:
    """Embeds text with an Ollama embedding model."""

    def __init__(
        self,
        *,
        model: str = DEFAULT_EMBEDDING_MODEL,
        api_base: str = DEFAULT_API_BASE,
        timeout: float = 60.0,
    ) -> None:
        self.model = model
        self.api_base = api_base.rstrip("/").removesuffix("/v1")
        self.timeout = timeout

    def _post(self, inputs: list[str]) -> list[list[float]]:
        body = json.dumps(
            {"model": self.model, "input": inputs, "keep_alive": KEEP_ALIVE}
        ).encode()
        req = urllib.request.Request(
            f"{self.api_base}/api/embed",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode())
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise EmbeddingError(
                f"Embedding server unavailable at {self.api_base}: {type(exc).__name__}"
            ) from exc
        vectors = payload.get("embeddings") if isinstance(payload, dict) else None
        if not isinstance(vectors, list) or len(vectors) != len(inputs):
            raise EmbeddingError("Embedding server returned an unexpected response")
        try:
            return [validate_embedding(v) for v in vectors]
        except ValueError as exc:
            raise EmbeddingError(
                f"Embeddings must have {EMBEDDING_DIMENSIONS} finite values: {exc}"
            ) from exc

    async def embed_query(self, text: str) -> list[float]:
        """The query vector ("query: " prefix + normalized text)."""
        inputs = [QUERY_PREFIX + normalize_for_embedding(text)]
        return (await asyncio.to_thread(self._post, inputs))[0]

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]:
        """Passage vectors (normalized, no prefix), in batches. Synchronous."""
        vectors: list[list[float]] = []
        for start in range(0, len(texts), BATCH_SIZE):
            batch = [
                normalize_for_embedding(t) for t in texts[start : start + BATCH_SIZE]
            ]
            vectors.extend(self._post(batch))
        return vectors
