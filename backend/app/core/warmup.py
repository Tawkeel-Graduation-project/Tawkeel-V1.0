"""Load the local models when the backend starts (speed, SCRUM-462).

On a CPU, Ollama needs several seconds to load a model, and it unloads idle
models. Without a warm-up the first question after a start or a pause also
pays that cost. This sends one tiny embedding request and one empty generate
request (which only loads the model) in a background thread, so startup is
not delayed and failures are only logged.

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

from services.rag.embedder import DEFAULT_API_BASE, KEEP_ALIVE, OllamaEmbedder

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


def _run(settings: Any) -> None:
    llm_base = _ollama_base(settings.llm_api_base)
    embed_base = _ollama_base(settings.embedding_api_base or settings.llm_api_base)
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


def start_warmup(settings: Any) -> threading.Thread | None:
    """Start the warm-up thread, or None when it doesn't apply."""
    provider = str(getattr(settings, "llm_provider", "")).strip().lower()
    if not getattr(settings, "model_warmup", False) or provider not in LOCAL_PROVIDERS:
        return None
    thread = threading.Thread(target=_run, args=(settings,), daemon=True)
    thread.start()
    return thread
