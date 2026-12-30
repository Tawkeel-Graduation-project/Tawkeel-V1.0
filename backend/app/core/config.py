"""Environment-backed application settings."""

import sys
from datetime import date
from decimal import Decimal
from functools import lru_cache
from ipaddress import ip_address
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.versioning import UNVERSIONED_DEPRECATED_ON

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
# backend/ locally, /app in the image: both hold data/eval/results.
BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

JWT_ALGORITHM = "HS256"
EMAIL_PROVIDERS = ("console", "resend")


def _is_public_https_url(url: str) -> bool:
    """https with a host that is not this machine (localhost or loopback)."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return False
    if parts.scheme != "https" or not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        address = ip_address(host)
    except ValueError:
        return True  # a domain name
    return not (address.is_loopback or address.is_unspecified)


class ModelPrice(BaseModel):
    """USD per one million tokens."""

    input_per_1m_usd: Decimal = Field(ge=0)
    output_per_1m_usd: Decimal = Field(ge=0)


class Settings(BaseSettings):
    """Settings required to start the backend."""

    app_env: str = "development"
    log_level: str = "INFO"
    database_url: str
    jwt_secret_key: SecretStr
    access_token_expire_minutes: int = Field(default=30, ge=1, le=1440)
    # Refresh tokens (SCRUM-567). A token expires after this many days without a
    # refresh; a session ends this many days after its login at the latest.
    refresh_token_expire_days: int = Field(default=14, ge=1, le=90)
    refresh_token_max_family_days: int = Field(default=30, ge=1, le=365)
    # Presenting a used token again within this time, while its replacement is
    # unused, is refused but does not revoke the session. 0 = always revoke.
    refresh_reuse_grace_seconds: int = Field(default=30, ge=0, le=300)
    # /auth/refresh, per process (in memory): refused requests per client IP,
    # and successful ones per session (token family).
    refresh_rate_limit_ip_max_failures: int = Field(default=60, ge=1, le=10_000)
    refresh_rate_limit_per_family: int = Field(default=10, ge=1, le=1000)
    refresh_rate_limit_window_seconds: int = Field(default=900, ge=1, le=86400)
    login_rate_limit_ip_max_failures: int = Field(default=20, ge=1, le=100)
    login_rate_limit_email_max_failures: int = Field(default=5, ge=1, le=100)
    login_rate_limit_window_seconds: int = Field(default=900, ge=1, le=86400)
    login_rate_limit_max_tracked_keys: int = Field(default=10_000, ge=1, le=10_000)
    # Proxies in front of the app that append to X-Forwarded-For. The client IP is
    # the Nth entry from the right; 0 ignores the header (app.core.client_ip).
    trusted_proxy_hops: int = Field(default=0, ge=0, le=10)

    # Email (SCRUM-562). "console" logs each email instead of sending it (local
    # development and tests only; refused when APP_ENV=production). "resend"
    # sends through Resend and needs RESEND_API_KEY.
    email_provider: str = Field(default="console")
    resend_api_key: SecretStr | None = Field(default=None)
    resend_api_base: str = Field(default="https://api.resend.com")
    resend_timeout_seconds: float = Field(default=10.0, ge=1.0, le=60.0)
    email_from: str = Field(default="Tawkeel <onboarding@resend.dev>")
    # Where the emailed links point (the Next.js app), without a trailing slash.
    frontend_url: str = Field(default="http://localhost:3000")
    email_verification_token_ttl_hours: int = Field(default=24, ge=1, le=168)
    password_reset_token_ttl_minutes: int = Field(default=30, ge=5, le=120)
    # forgot-password and resend-verification, per process (in memory).
    email_rate_limit_per_email: int = Field(default=3, ge=1, le=100)
    email_rate_limit_per_ip: int = Field(default=10, ge=1, le=1000)
    email_rate_limit_window_seconds: int = Field(default=3600, ge=60, le=86400)

    # Guest abuse protection & CAPTCHA (SCRUM-491, SCRUM-555)
    turnstile_enabled: bool = Field(default=False)
    turnstile_secret_key: SecretStr | None = Field(default=None)
    turnstile_verify_url: str = Field(
        default="https://challenges.cloudflare.com/turnstile/v0/siteverify"
    )
    turnstile_expected_hostname: str | None = Field(default=None)
    guest_session_ip_limit: int = Field(default=10, ge=1, le=1000)
    guest_session_device_limit: int = Field(default=5, ge=1, le=1000)
    guest_ai_ip_limit: int = Field(default=30, ge=1, le=1000)
    guest_ai_device_limit: int = Field(default=20, ge=1, le=1000)
    # Failed POST /guest/claim requests per signed-in user, in the same window.
    guest_claim_user_max_failures: int = Field(default=20, ge=1, le=1000)
    guest_rate_limit_window_seconds: int = Field(default=900, ge=1, le=86400)
    # Guest sessions (SCRUM-538). A session ends at whichever comes first: the
    # absolute lifetime, or this many idle minutes since the last request.
    # SCRUM-541 deletes sessions past either limit.
    guest_session_ttl_seconds: int = Field(default=86400, ge=60, le=604800)
    guest_session_idle_minutes: int = Field(default=30, ge=5, le=1440)
    # Cleanup job (SCRUM-541, scripts.cleanup_guests): a session is
    # deleted only this grace margin after it expires or reaches the idle
    # limit, so a session still in use is never caught mid-request. At least 5:
    # last_active_at can be 60 s old, and a slow answer can stream for minutes.
    guest_cleanup_grace_minutes: int = Field(default=5, ge=5, le=120)
    # Due sessions looked up at a time (each is deleted in its own transaction).
    guest_cleanup_batch_size: int = Field(default=100, ge=1, le=5000)

    # Seconds between two background readiness checks (SCRUM-444). A result older
    # than three intervals counts as not ready. At least 60: a check can take a
    # minute, and three shorter intervals could end before the next result.
    readiness_interval_seconds: int = Field(default=60, ge=60, le=3600)

    # AI endpoint rate limiting (SCRUM-520)
    ai_rate_limit_max_requests: int = Field(default=30, ge=1, le=1000)
    ai_rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)

    # Free questions (SCRUM-542): an account's balance is brought up to this
    # at its first question of each Cairo month; a guest session gets
    # CREDITS_GUEST_GRANT once. 0 means no free questions.
    credits_account_monthly: int = Field(default=30, ge=0, le=10_000)
    credits_guest_grant: int = Field(default=3, ge=0, le=100)
    # LLM provider settings (online vs local)
    llm_provider: str = Field(default="mock")
    llm_model: str = Field(default="tawkeel-legal-v1")
    llm_api_base: str | None = Field(default=None)
    llm_api_key: SecretStr | None = Field(default=None)
    llm_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    # Per model call. A local 7B model takes ~25-45 s per answer, and one RAG
    # answer can make up to 3 calls (repair + transient retry): ~6 min worst case,
    # so the HTTP endpoint should set its own overall deadline.
    llm_timeout_seconds: float = Field(default=120.0, ge=1.0, le=600.0)
    # Attempts per model call on 429/5xx/network/timeout (1 = no retry), with
    # exponential backoff from llm_retry_backoff_seconds. Applies to openai;
    # a local model keeps one attempt.
    llm_max_attempts: int = Field(default=3, ge=1, le=6)
    llm_retry_backoff_seconds: float = Field(default=0.5, ge=0.0, le=30.0)
    # LLM_PROVIDER=openai (SCRUM-526). Client text is only sent through a
    # registered redaction filter (services.llm.outbound); the override below
    # sends it unredacted and is for local development only.
    openai_api_key: SecretStr | None = Field(default=None)
    # OpenAI retires models: check its deprecations page before a release
    # (gpt-4o-mini stops on 14 January 2027). LLM_PRICES needs the same name.
    openai_model: str | None = Field(default="gpt-6-luna")
    # Sent as reasoning_effort, and temperature is then left out: reasoning
    # models can refuse it. Empty for a model without reasoning.
    openai_reasoning_effort: str | None = Field(default="none")
    openai_api_base: str = Field(default="https://api.openai.com")
    # Per attempt, and for the whole call across all attempts and waits.
    openai_timeout_seconds: float = Field(default=30.0, ge=1.0, le=600.0)
    openai_total_deadline_seconds: float = Field(default=60.0, ge=1.0, le=600.0)
    llm_allow_unredacted: bool = Field(default=False)
    # SCRUM-487: with LLM_PROVIDER=openai, answer with the local model (LLM_MODEL
    # at LLM_API_BASE) when OpenAI is down, rate limited, over the monthly
    # budget or misconfigured. "local" (or "ollama"), or unset for none.
    llm_fallback_provider: str | None = Field(default=None)
    # Circuit breaker: after this many consecutive OpenAI failures within the
    # window, skip OpenAI for the cool-down, then probe it with one call.
    llm_fallback_failure_threshold: int = Field(default=3, ge=1, le=100)
    llm_fallback_failure_window_seconds: float = Field(default=60.0, ge=1.0)
    llm_fallback_cooldown_seconds: float = Field(default=60.0, ge=1.0)
    redaction_encryption_key: SecretStr | None = Field(default=None)
    redaction_hmac_key: SecretStr | None = Field(default=None)
    verification_encryption_key: SecretStr | None = Field(default=None)
    verification_storage_dir: str = Field(default=".verification_docs")
    # A rejected lawyer's images are kept this long so they can replace just
    # the bad one; then the purge job deletes them (SCRUM-556).
    verification_rejected_retention_days: int = Field(default=14, ge=1, le=90)
    # Encrypted backups (SCRUM-518, docs/backups.md). Only the backup scripts
    # read these. The key is the age PUBLIC key; the private one never goes here.
    backup_dir: Path | None = Field(default=None)
    backup_public_key: str | None = Field(default=None)
    backup_retention_days: int = Field(default=14, ge=1, le=365)
    # Saved evaluation runs shown on the admin screens (SCRUM-438, SCRUM-439).
    eval_results_dir: Path = Field(default=BACKEND_ROOT / "data" / "eval" / "results")

    # Spending guard (SCRUM-484). Prices per model in USD per 1M tokens, as
    # JSON: LLM_PRICES='{"gpt-4o-mini": {"input_per_1m_usd": 0.15,
    # "output_per_1m_usd": 0.6}}'. An openai model without a price, or openai
    # without a monthly budget, refuses to start (the cap could not work).
    llm_prices: dict[str, ModelPrice] = Field(default_factory=dict)
    # Team cap per calendar month (Africa/Cairo). 0 = no cap (local/mock only).
    llm_monthly_budget_usd: Decimal = Field(default=Decimal(0), ge=0, decimal_places=6)
    # Tokens per user (or guest session) per Cairo day. 0 = off.
    llm_user_daily_token_limit: int = Field(default=0, ge=0)
    # Optional Slack/Discord-compatible webhook for the 80% / 100% alerts.
    budget_alert_webhook_url: SecretStr | None = Field(default=None)

    # RAG answer chain. rag_top_k is bounded by the retrieval limit (50); at most
    # 8 sources reach the model. rag_max_distance is a cosine distance (0 to 2);
    # None keeps every retrieved result until a threshold is measured.
    # retrieval_min_score is the minimum confidence score (cosine similarity,
    # 0.0 to 1.0, higher = better) required to proceed with answer generation.
    # If no result meets this threshold, the chain returns a refusal without
    # calling the model. A score equal to the threshold is accepted.
    # The default is calibrated below (it is a similarity: 1 - cosine distance).
    rag_top_k: int = Field(default=8, ge=1, le=50)
    rag_max_distance: float | None = Field(default=None, ge=0.0, le=2.0)
    # Calibrated 26 Dec 2026 with scripts/measure_retrieval.py (snowflake-arctic-
    # embed2, Labour Law 14/2025 only, top 3): questions the law answers scored
    # 0.45-0.67, unrelated ones 0.22-0.41 (eviction 0.408, traffic fine 0.406,
    # which 0.40 let through). The 35 Law 14/2025 retrieval questions score
    # 0.47 or more. Re-measure when another law is loaded: with the consumer
    # and personal data laws, 2 of their 23 questions score below 0.43.
    # (Law 12/2003, 1 Dec: 0.43-0.63 answered, 0.22-0.43 unrelated, 0.40.)
    retrieval_min_score: float = Field(default=0.43, ge=0.0, le=1.0)

    # Legal chat: re-ask the model once when an answer cites unknown sources
    # (as in the SCRUM-325 evaluation). Off by default: on a CPU it doubles the
    # wait; wrong citations are shown as "unsupported" instead.
    rag_repair_answers: bool = Field(default=False)
    # Load the Ollama models when the backend starts, so the first question
    # doesn't also wait for loading. Only used with LLM_PROVIDER=ollama/local.
    model_warmup: bool = Field(default=True)

    # Legal chat speed on a CPU (SCRUM-462). The chat reads fewer articles,
    # each cut to the sentences closest to the question (characters per
    # article), and writes at most rag_chat_max_claims short sentences; the
    # model is stopped once they are written. rag_top_k stays for evaluation.
    rag_chat_top_k: int = Field(default=3, ge=1, le=8)
    rag_chat_max_claims: int = Field(default=3, ge=1, le=10)
    rag_chat_source_chars: int = Field(default=1000, ge=200, le=10000)
    # Reuse saved answers for repeated questions (services/rag/answer_cache.py).
    # The file path is relative to where the backend is started; empty keeps
    # answers in memory only. rag_answer_cache_similarity: how close a reworded
    # question must be (cosine similarity of the question embeddings).
    rag_answer_cache: bool = Field(default=True)
    rag_answer_cache_path: str = Field(default=".cache/rag_answers.json")
    rag_answer_cache_similarity: float = Field(default=0.95, gt=0.0, le=1.0)

    # Who embeds questions and articles: ollama or openai (OPENAI_API_KEY and
    # OPENAI_API_BASE; the question is redacted first). After changing it,
    # re-embed the law: scripts.load_corpus --replace.
    embedding_provider: Literal["ollama", "openai"] = Field(default="ollama")
    openai_embedding_model: str = Field(default="text-embedding-3-small", min_length=1)
    # Embedding model for the legal RAG chain (SCRUM-459), served by Ollama.
    # None for the base URL means LLM_API_BASE, else http://localhost:11434.
    embedding_model: str = Field(default="snowflake-arctic-embed2")
    embedding_api_base: str | None = Field(default=None)

    # Error tracking (SCRUM-601): Sentry or GlitchTip. No DSN: fully off.
    sentry_dsn: SecretStr | None = Field(default=None)
    sentry_environment: str | None = Field(default=None)  # default: APP_ENV
    sentry_release: str | None = Field(default=None)  # e.g. the git commit

    # Browser origins allowed to call the API (the Next.js frontend). Set as a
    # JSON list, e.g. CORS_ORIGINS='["https://tawkeel.example"]'.
    cors_origins: list[str] = Field(
        default=["http://localhost:3000", "http://127.0.0.1:3000"]
    )

    # The unversioned API paths announce this removal date in the Sunset header
    # (SCRUM-568). Nothing is switched off automatically on that day.
    api_unversioned_sunset: date = Field(
        default=date(2027, 2, 15), ge=UNVERSIONED_DEPRECATED_ON
    )

    # Intake agent (SCRUM-336/337). The cap must leave room for the 10 fields.
    intake_max_questions: int = Field(default=15, ge=10, le=50)
    # An open intake with no activity this long is closed as abandoned.
    intake_abandon_after_hours: float = Field(default=24.0, gt=0, le=720)
    # scripts.expire_requests closes a request no lawyer answered for this long.
    request_expire_after_hours: int = Field(default=48, ge=1, le=720)
    # Requests a client can send in 24 hours: to one lawyer, and in all.
    request_limit_per_lawyer: int = Field(default=3, ge=1, le=1000)
    request_limit_per_client: int = Field(default=10, ge=1, le=1000)

    model_config = SettingsConfigDict(
        env_file=REPOSITORY_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    @field_validator("jwt_secret_key")
    @classmethod
    def validate_jwt_secret_key(cls, v: SecretStr) -> SecretStr:
        secret = v.get_secret_value()
        if secret.startswith("replace_with"):
            raise ValueError("JWT_SECRET_KEY must not be a placeholder value")
        if len(secret.strip()) < 32:
            raise ValueError("JWT_SECRET_KEY must be at least 32 characters long")
        if secret != secret.strip():
            raise ValueError(
                "JWT_SECRET_KEY must not contain leading or trailing whitespace"
            )
        if len(set(secret)) < 8:
            raise ValueError(
                "JWT_SECRET_KEY must contain at least 8 distinct characters"
            )
        return v

    @field_validator(
        "redaction_encryption_key",
        "redaction_hmac_key",
        "verification_encryption_key",
    )
    @classmethod
    def validate_redaction_secret(
        cls, v: SecretStr | None, info: ValidationInfo
    ) -> SecretStr | None:
        if v is None:
            return None
        secret = v.get_secret_value()
        if not secret:
            return None
        key_name = (info.field_name or "encryption_key").upper()
        if secret.startswith("replace_with"):
            raise ValueError(f"{key_name} must not be a placeholder value")
        if len(secret.strip()) < 32:
            raise ValueError(f"{key_name} must be at least 32 characters long")
        return v

    @field_validator("backup_dir", mode="before")
    @classmethod
    def empty_backup_dir_is_unset(cls, v: object) -> object:
        return v or None  # Path("") would be the current folder

    @field_validator("llm_provider")
    @classmethod
    def validate_llm_provider(cls, v: str) -> str:
        provider = v.strip().lower()
        if not provider:
            raise ValueError("llm_provider must not be empty")
        return provider

    @field_validator("llm_fallback_provider")
    @classmethod
    def validate_llm_fallback_provider(cls, v: str | None) -> str | None:
        value = (v or "").strip().lower()
        if value in ("", "none"):
            return None
        if value not in ("local", "ollama"):
            raise ValueError("llm_fallback_provider must be local, ollama or unset")
        return value

    @field_validator("openai_reasoning_effort")
    @classmethod
    def validate_openai_reasoning_effort(cls, v: str | None) -> str | None:
        return (v or "").strip().lower() or None

    @field_validator("embedding_provider", mode="before")
    @classmethod
    def normalize_embedding_provider(cls, v: object) -> object:
        return (v.strip().lower() or "ollama") if isinstance(v, str) else v

    @field_validator("llm_model")
    @classmethod
    def validate_llm_model(cls, v: str) -> str:
        model = v.strip()
        if not model:
            raise ValueError("llm_model must not be empty")
        return model

    @field_validator("email_provider")
    @classmethod
    def validate_email_provider(cls, v: str) -> str:
        provider = v.strip().lower()
        if provider not in EMAIL_PROVIDERS:
            raise ValueError(
                f"EMAIL_PROVIDER must be one of: {', '.join(EMAIL_PROVIDERS)}"
            )
        return provider

    @field_validator("resend_api_key")
    @classmethod
    def validate_resend_api_key(cls, v: SecretStr | None) -> SecretStr | None:
        if v is None or not v.get_secret_value().strip():
            return None
        if v.get_secret_value().startswith("replace_with"):
            raise ValueError("RESEND_API_KEY must not be a placeholder value")
        return v

    @field_validator("frontend_url")
    @classmethod
    def validate_frontend_url(cls, v: str) -> str:
        url = v.strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise ValueError("FRONTEND_URL must start with http:// or https://")
        return url

    @field_validator("email_from")
    @classmethod
    def validate_email_from(cls, v: str) -> str:
        sender = v.strip()
        if not sender or "@" not in sender:
            raise ValueError("EMAIL_FROM must contain an email address")
        return sender

    @model_validator(mode="after")
    def validate_email_delivery(self) -> "Settings":
        # SCRUM-562: the console sender writes live reset links to the logs and
        # delivers nothing, so production must use a real provider.
        if self.is_production and self.email_provider == "console":
            raise ValueError(
                "EMAIL_PROVIDER=console is not allowed when APP_ENV=production; "
                "set EMAIL_PROVIDER=resend and RESEND_API_KEY"
            )
        if self.email_provider == "resend" and self.resend_api_key is None:
            raise ValueError("RESEND_API_KEY is required when EMAIL_PROVIDER=resend")
        # The emailed links carry live tokens and must open on the user's device.
        if self.is_production and not _is_public_https_url(self.frontend_url):
            raise ValueError(
                "FRONTEND_URL must be an https URL and not localhost when "
                "APP_ENV=production"
            )
        return self

    @model_validator(mode="after")
    def validate_llm_fallback_base(self) -> "Settings":
        # SCRUM-487 review: the fallback gets the client's unredacted text, so
        # it must be a local model on this machine or a private network.
        from services.llm.fallback import is_private_base

        base = self.llm_api_base or "http://localhost:11434"
        if (
            self.llm_provider == "openai"
            and self.llm_fallback_provider is not None
            and not is_private_base(base)
        ):
            raise ValueError(
                "LLM_FALLBACK_PROVIDER=local sends unredacted client text to "
                "LLM_API_BASE, which must be localhost or a loopback/private IP "
                "address (not a hostname)"
            )
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() == "production"

    @property
    def sqlalchemy_database_url(self) -> str:
        """Convert postgresql:// URL to postgresql+psycopg:// for SQLAlchemy."""
        return self.database_url.replace("postgresql://", "postgresql+psycopg://", 1)


@lru_cache
def get_settings() -> Settings:
    """Load settings from the environment and local development env file."""

    return Settings()
