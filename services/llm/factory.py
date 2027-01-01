"""Provider registry and factory for resolving configured LLM providers."""

from collections.abc import Callable
from typing import Any, Protocol

from services.llm.exceptions import LLMConfigurationError
from services.llm.fallback import CircuitBreaker, FallbackProvider, is_private_base
from services.llm.provider import BaseLLMProvider
from services.llm.providers.local import LocalLLMProvider
from services.llm.providers.mock import MockLLMProvider
from services.llm.providers.openai import DEFAULT_OPENAI_API_BASE, OpenAIProvider
from services.llm.usage import MeteredProvider


class LLMSettingsProtocol(Protocol):
    """Protocol defining the configuration fields needed by LLM providers."""

    llm_provider: str
    llm_model: str
    llm_api_base: str | None
    llm_api_key: Any
    llm_temperature: float
    llm_timeout_seconds: float


ProviderFactory = Callable[[Any], BaseLLMProvider]

_REGISTRY: dict[str, ProviderFactory] = {}


def register_provider(name: str, factory: ProviderFactory) -> None:
    """Register an LLM provider factory under a canonical name.

    Names are normalized to lower-case without whitespace.
    """
    normalized = name.strip().lower()
    if not normalized:
        raise ValueError("Provider name must not be empty")
    _REGISTRY[normalized] = factory


def list_available_providers() -> list[str]:
    """Return all currently registered provider names."""
    return sorted(_REGISTRY.keys())


def _build_mock_provider(settings: Any) -> BaseLLMProvider:
    model_name = getattr(settings, "llm_model", "mock-legal-v1")
    return MockLLMProvider(
        model_name=model_name,
    )


def _secret(settings: Any, field: str) -> str | None:
    value = getattr(settings, field, None)
    if hasattr(value, "get_secret_value"):
        value = value.get_secret_value()
    return str(value) if value else None


def _build_local_provider(settings: Any) -> BaseLLMProvider:
    model_name = getattr(settings, "llm_model", "qwen2.5:7b")
    api_base = getattr(settings, "llm_api_base", None) or "http://localhost:11434"
    api_key = _secret(settings, "llm_api_key")

    timeout = getattr(settings, "llm_timeout_seconds", 120.0)
    provider_name = getattr(settings, "llm_provider", "local").strip().lower()

    return LocalLLMProvider(
        model_name=model_name,
        api_base=api_base,
        api_key=api_key,
        timeout=timeout,
        provider_name=provider_name,
    )


def _build_openai_provider(settings: Any) -> BaseLLMProvider:
    return OpenAIProvider(
        model_name=getattr(settings, "openai_model", None),
        api_key=_secret(settings, "openai_api_key"),
        api_base=getattr(settings, "openai_api_base", None) or DEFAULT_OPENAI_API_BASE,
        timeout=getattr(settings, "openai_timeout_seconds", 30.0),
        total_deadline=getattr(settings, "openai_total_deadline_seconds", 60.0),
        max_attempts=getattr(settings, "llm_max_attempts", 3),
        retry_backoff=getattr(settings, "llm_retry_backoff_seconds", 0.5),
        allow_unredacted=getattr(settings, "llm_allow_unredacted", False),
        reasoning_effort=getattr(settings, "openai_reasoning_effort", None),
    )


# Register baseline default providers
register_provider("mock", _build_mock_provider)
register_provider("ollama", _build_local_provider)
register_provider("local", _build_local_provider)
register_provider("openai", _build_openai_provider)


def get_llm_provider(settings: Any | None = None) -> BaseLLMProvider:
    """Resolve and instantiate the configured LLM provider from settings.

    Feature code should always obtain their model via this function rather than
    directly instantiating vendor-specific client classes.
    """
    if settings is None:
        try:
            from app.core.config import get_settings

            settings = get_settings()
        except ImportError as exc:
            raise LLMConfigurationError(
                "No settings object provided and app.core.config could not be imported"
            ) from exc

    provider_name = getattr(settings, "llm_provider", "mock")
    provider_key = provider_name.strip().lower()

    factory = _REGISTRY.get(provider_key)
    if factory is None:
        available = ", ".join(list_available_providers())
        raise LLMConfigurationError(
            f"Unsupported or unregistered LLM provider: '{provider_name}'. "
            f"Available providers: [{available}]. "
            f"Check LLM_PROVIDER in your environment configuration."
        )

    # SCRUM-484: every call is budget-checked and recorded (services.llm.usage).
    # Callers bind who it is for: bind_usage(provider, user_id=..., purpose=...).
    provider = MeteredProvider(factory(settings))
    if fallback_configured(settings):
        # SCRUM-487: each attempt is metered on its own (local costs 0).
        return FallbackProvider(
            provider, MeteredProvider(_build_fallback(settings)), get_breaker(settings)
        )
    return provider


def fallback_configured(settings: Any) -> bool:
    """LLM_FALLBACK_PROVIDER=local, only meaningful with LLM_PROVIDER=openai,
    and only to a local model on our network: it gets unredacted client text
    (Settings refuses any other LLM_API_BASE at startup)."""
    primary = (getattr(settings, "llm_provider", "") or "").strip().lower()
    fallback = (getattr(settings, "llm_fallback_provider", None) or "").strip()
    return (
        primary == "openai"
        and fallback.lower() in ("local", "ollama")
        and is_private_base(_fallback_base(settings))
    )


def _fallback_base(settings: Any) -> str:
    return getattr(settings, "llm_api_base", None) or "http://localhost:11434"


def _build_fallback(settings: Any) -> BaseLLMProvider:
    """The local model, from the existing local settings (LLM_MODEL, ...)."""
    return LocalLLMProvider(
        model_name=getattr(settings, "llm_model", "qwen2.5:7b"),
        api_base=_fallback_base(settings),
        api_key=_secret(settings, "llm_api_key"),
        timeout=getattr(settings, "llm_timeout_seconds", 120.0),
        provider_name="local",
    )


_breaker: CircuitBreaker | None = None


def get_breaker(settings: Any) -> CircuitBreaker:
    """The process-wide breaker: every request shares what the last ones saw."""
    global _breaker
    if _breaker is None:
        _breaker = CircuitBreaker(
            threshold=getattr(settings, "llm_fallback_failure_threshold", 3),
            window=getattr(settings, "llm_fallback_failure_window_seconds", 60.0),
            cooldown=getattr(settings, "llm_fallback_cooldown_seconds", 60.0),
        )
    return _breaker


def reset_breaker() -> None:
    """Forget the breaker (tests, or a settings change)."""
    global _breaker
    _breaker = None
