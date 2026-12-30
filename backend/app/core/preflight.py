"""The configuration checks the app needs to pass before it can start.

The app runs them in its lifespan. The container runs them once more before the
migrations (``python -m app.core.preflight``, docker-entrypoint.sh): a wrong
setting must stop it before Alembic changes the database, not after (SCRUM-599).
Nothing here connects to the database or to a model.
"""

import sys

from services.llm.factory import get_llm_provider
from services.llm.outbound import get_outbound_filter, register_outbound_filter
from services.llm.redaction.crypto import require_redaction_keys
from services.llm.redaction.outbound_filter import (
    AuditingOutboundFilter,
    build_default_outbound_filter,
)
from services.llm.usage import configure_meter, get_meter
from services.rag.embedder import build_embedder, uses_openai_embeddings
from services.security.verification_storage import require_verification_key

from app.core.config import Settings, get_settings
from app.core.error_tracking import init_error_tracking
from app.core.logging import configure_logging
from app.llm.metering import build_meter


def register_redaction(settings: Settings) -> None:
    """Register the outbound PII redaction filter, before ``check_config``, so
    provider=openai starts cleanly and never sends raw text (SCRUM-483)."""
    if not settings.llm_allow_unredacted:
        register_outbound_filter(build_default_outbound_filter())


def check_config(settings: Settings) -> None:
    """Fail now, not at the first upload or AI call: verification storage and
    online-provider redaction / pricing secrets must be present at boot. Also sets
    up the spending guard."""
    require_verification_key(settings)
    if settings.llm_allow_unredacted and isinstance(
        get_outbound_filter(), AuditingOutboundFilter
    ):
        register_outbound_filter(None)
    if (
        (settings.llm_provider == "openai" or uses_openai_embeddings(settings))
        and not settings.llm_allow_unredacted
        and isinstance(get_outbound_filter(), AuditingOutboundFilter)
    ):
        require_redaction_keys(settings)
    if uses_openai_embeddings(settings):
        build_embedder(settings)  # no key: fail now, not at the first question
    provider = get_llm_provider(settings)
    configure_meter(build_meter(settings))
    get_meter().require_configured(provider.name, provider.model_name)


def main() -> None:
    try:
        settings = get_settings()
        configure_logging(settings.log_level)
        init_error_tracking(settings)  # a malformed SENTRY_DSN stops the app too
        register_redaction(settings)
        check_config(settings)
    except Exception as exc:  # whatever it is, the app could not start either
        sys.exit(f"Wrong configuration, the app can't start: {exc}")


if __name__ == "__main__":
    main()
