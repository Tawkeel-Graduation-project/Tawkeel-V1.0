"""Embedding models for the legal RAG chain (SCRUM-459).

``OllamaEmbedder`` implements ``services.rag.retrieval.QueryEmbedder`` and
also embeds passages for loading the corpus (SCRUM-460). It calls Ollama's
``/api/embed`` with ``snowflake-arctic-embed2`` by default: the Ollama build of
``Snowflake/snowflake-arctic-embed-l-v2.0``, recommended in
``docs/embedding-model-comparison.md`` (1024 dimensions, cosine).

As in that comparison, queries get the ``"query: "`` prefix and passages none,
and both get the same light Arabic normalization. Changing the model or the
normalization means reloading every passage.

``OpenAIEmbedder`` (EMBEDDING_PROVIDER=openai) uses OpenAI's embeddings API
instead, cut to the same 1024 dimensions, so the database column is unchanged.
``build_embedder`` picks one from the settings.
"""

from __future__ import annotations

import asyncio
import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from app.db.vector_store import EMBEDDING_DIMENSIONS, validate_embedding
from services.llm.exceptions import LLMConfigurationError, LLMError
from services.llm.models import LLMMessage
from services.llm.outbound import check_outbound_ready, prepare_outbound
from services.llm.providers.local import LocalLLMProvider
from services.llm.providers.openai import DEFAULT_OPENAI_API_BASE

DEFAULT_EMBEDDING_MODEL = "snowflake-arctic-embed2"
DEFAULT_API_BASE = "http://localhost:11434"
QUERY_PREFIX = "query: "
DEFAULT_OPENAI_EMBEDDING_MODEL = "text-embedding-3-small"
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


def _valid_vectors(vectors: object, expected: int) -> list[list[float]]:
    if not isinstance(vectors, list) or len(vectors) != expected:
        raise EmbeddingError("Embedding server returned an unexpected response")
    try:
        return [validate_embedding(v) for v in vectors]
    except ValueError as exc:
        raise EmbeddingError(
            f"Embeddings must have {EMBEDDING_DIMENSIONS} finite values: {exc}"
        ) from exc


def _in_batches(
    texts: Sequence[str], post: Callable[[list[str]], list[list[float]]]
) -> list[list[float]]:
    vectors: list[list[float]] = []
    for start in range(0, len(texts), BATCH_SIZE):
        batch = [normalize_for_embedding(t) for t in texts[start : start + BATCH_SIZE]]
        vectors.extend(post(batch))
    return vectors


class Embedder(Protocol):
    """Embeds questions for the chat and passages for loading the corpus."""

    async def embed_query(self, text: str) -> list[float]: ...

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]: ...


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
        return _valid_vectors(vectors, len(inputs))

    async def embed_query(self, text: str) -> list[float]:
        """The query vector ("query: " prefix + normalized text)."""
        inputs = [QUERY_PREFIX + normalize_for_embedding(text)]
        return (await asyncio.to_thread(self._post, inputs))[0]

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]:
        """Passage vectors (normalized, no prefix), in batches. Synchronous."""
        return _in_batches(texts, self._post)


class _OpenAIHttp(LocalLLMProvider):
    """The shared HTTP client's retries and error mapping, for embeddings."""

    _label = "OpenAI"
    _error_detail = False  # error bodies can echo part of the key


class OpenAIEmbedder:
    """Embeds text with OpenAI's embeddings API.

    A question is client text: it goes through the outbound filter first, like
    every chat call (``services.llm.outbound``), and is refused without one.
    Passages are the published text of the law and are sent as they are.
    """

    def __init__(
        self,
        *,
        api_key: str | None,
        model: str = DEFAULT_OPENAI_EMBEDDING_MODEL,
        api_base: str = DEFAULT_OPENAI_API_BASE,
        timeout: float = 30.0,
        total_deadline: float = 60.0,
        max_attempts: int = 3,
        retry_backoff: float = 0.5,
        allow_unredacted: bool = False,
    ) -> None:
        if not api_key:
            raise LLMConfigurationError(
                "OPENAI_API_KEY is required when EMBEDDING_PROVIDER=openai"
            )
        self.model = model
        self.api_base = api_base.rstrip("/").removesuffix("/v1")
        self.allow_unredacted = allow_unredacted
        self._http = _OpenAIHttp(
            model_name=model,
            api_base=self.api_base,
            api_key=api_key,
            timeout=min(timeout, total_deadline),
            max_attempts=max_attempts,
            retry_backoff=retry_backoff,
            total_deadline=total_deadline,
        )

    def __repr__(self) -> str:  # never show the key
        return f"OpenAIEmbedder(model={self.model!r}, api_base={self.api_base!r})"

    def _post(self, inputs: list[str]) -> list[list[float]]:
        req = urllib.request.Request(
            f"{self.api_base}/v1/embeddings",
            data=json.dumps(
                {
                    "model": self.model,
                    "input": inputs,
                    "dimensions": EMBEDDING_DIMENSIONS,
                }
            ).encode(),
            headers={"Content-Type": "application/json", **self._http._auth_headers()},
            method="POST",
        )
        try:
            payload = json.loads(
                self._http._with_retries(lambda: self._http._read(req)).decode()
            )
            rows = sorted(payload["data"], key=lambda row: row["index"])
            vectors = [row["embedding"] for row in rows]
        except LLMError as exc:
            raise EmbeddingError(f"OpenAI embeddings failed: {exc}") from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise EmbeddingError("OpenAI returned an unexpected response") from exc
        return _valid_vectors(vectors, len(inputs))

    def _query(self, text: str) -> list[float]:
        call = prepare_outbound(
            [LLMMessage.user(text)], allow_unredacted=self.allow_unredacted
        )
        return self._post([normalize_for_embedding(call.messages[0].content)])[0]

    async def embed_query(self, text: str) -> list[float]:
        """The query vector (redacted, then normalized; no prefix)."""
        return await asyncio.to_thread(self._query, text)

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]:
        """Passage vectors (normalized), in batches. Synchronous."""
        return _in_batches(texts, self._post)


def uses_openai_embeddings(settings: Any) -> bool:
    return getattr(settings, "embedding_provider", "ollama") == "openai"


def build_embedder(settings: Any) -> Embedder:
    """The embedder chosen by EMBEDDING_PROVIDER."""
    if not uses_openai_embeddings(settings):
        return OllamaEmbedder(
            model=settings.embedding_model,
            api_base=settings.embedding_api_base
            or settings.llm_api_base
            or DEFAULT_API_BASE,
            timeout=settings.llm_timeout_seconds,
        )
    key = settings.openai_api_key
    check_outbound_ready(allow_unredacted=settings.llm_allow_unredacted)
    return OpenAIEmbedder(
        api_key=key.get_secret_value() if key else None,
        model=settings.openai_embedding_model,
        api_base=settings.openai_api_base,
        timeout=settings.openai_timeout_seconds,
        total_deadline=settings.openai_total_deadline_seconds,
        max_attempts=settings.llm_max_attempts,
        retry_backoff=settings.llm_retry_backoff_seconds,
        allow_unredacted=settings.llm_allow_unredacted,
    )
