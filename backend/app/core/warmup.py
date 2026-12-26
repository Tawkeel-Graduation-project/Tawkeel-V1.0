"""Load the local models when the backend starts (speed, SCRUM-462).

On a CPU, Ollama needs several seconds to load a model, and it unloads idle
models. Without a warm-up the first question after a start or a pause also
pays that cost. This sends one tiny embedding request and one empty generate
request (which only loads the model) in a background thread, so startup is
not delayed and failures are only logged. Then it sends the start of the
legal chat's prompt (rules and JSON schema, the same for every question) for
one token: Ollama keeps what it read, so the first real question doesn't
spend ~25 s reading it (measured 1 Dec: 42 s to the first sentence on a
fresh prompt start, 17 s after).

Ollama keeps a model for ``KEEP_ALIVE`` after these calls; chat requests made
through the OpenAI-compatible endpoint use Ollama's own default (5 minutes)
unless OLLAMA_KEEP_ALIVE is set on the Ollama server.
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.request
from typing import Any

from services.llm.models import LLMParameters
from services.llm.providers.local import LocalLLMProvider
from services.llm.structured import _structured_parameters
from services.llm.usage import OTHER, MeteredProvider, UsageContext
from services.rag.embedder import (
    DEFAULT_API_BASE,
    KEEP_ALIVE,
    OllamaEmbedder,
    uses_openai_embeddings,
)
from services.rag.fast import chat_prompt_start
from services.rag.schemas import LegalAnswer

logger = logging.getLogger(__name__)

LOCAL_PROVIDERS = {"ollama", "local"}


def _ollama_base(url: str | None) -> str:
    return (url or DEFAULT_API_BASE).rstrip("/").removesuffix("/v1")


def _load_chat_model(api_base: str, model: str) -> None:
    body = json.dumps({"model": model, "prompt": "", "keep_alive": KEEP_ALIVE})
    req = urllib.request.Request(
        f"{api_base}/api/generate",
        data=body.encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        resp.read()


def _read_chat_prompt(api_base: str, settings: Any) -> None:
    # Metered like every call (SCRUM-484): local, so free, but recorded.
    provider = MeteredProvider(
        LocalLLMProvider(model_name=settings.llm_model, api_base=api_base, timeout=300),
        UsageContext(purpose=OTHER),
    )
    params = _structured_parameters(
        LLMParameters(temperature=0.0, max_tokens=1), LegalAnswer
    )
    provider.generate(
        chat_prompt_start(getattr(settings, "rag_chat_max_claims", None)), params
    )


def _run(settings: Any) -> None:
    llm_base = _ollama_base(settings.llm_api_base)
    embed_base = _ollama_base(settings.embedding_api_base or settings.llm_api_base)
    if not uses_openai_embeddings(settings):  # nothing to load at OpenAI
        try:
            OllamaEmbedder(
                model=settings.embedding_model, api_base=embed_base, timeout=300
            ).embed_passages(["تهيئة"])
            logger.info("Model warm-up: embedding model loaded")
        except Exception as exc:
            logger.warning("Model warm-up: embedding model failed: %s", exc)
    try:
        _load_chat_model(llm_base, settings.llm_model)
        logger.info("Model warm-up: %s loaded", settings.llm_model)
    except Exception as exc:
        logger.warning("Model warm-up: %s failed: %s", settings.llm_model, exc)
        return
    try:
        _read_chat_prompt(llm_base, settings)
        logger.info("Model warm-up: legal chat prompt read")
    except Exception as exc:
        logger.warning("Model warm-up: legal chat prompt failed: %s", exc)


def start_warmup(settings: Any) -> threading.Thread | None:
    """Start the warm-up thread, or None when it doesn't apply."""
    provider = str(getattr(settings, "llm_provider", "")).strip().lower()
    if not getattr(settings, "model_warmup", False) or provider not in LOCAL_PROVIDERS:
        return None
    thread = threading.Thread(target=_run, args=(settings,), daemon=True)
    thread.start()
    return thread
