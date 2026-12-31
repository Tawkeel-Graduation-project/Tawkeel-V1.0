"""Builds the LLM spending guard from settings (SCRUM-484)."""

from decimal import Decimal

from services.llm.factory import fallback_configured
from services.llm.ledger import SqlLedger
from services.llm.usage import Meter, Price

from app.core.config import Settings
from app.db.session import get_session_factory


def build_meter(settings: Settings) -> Meter:
    webhook = settings.budget_alert_webhook_url
    return Meter(
        SqlLedger(get_session_factory()),
        prices={
            model: Price(p.input_per_1m_usd, p.output_per_1m_usd)
            for model, p in settings.llm_prices.items()
        },
        monthly_budget_micros=int(settings.llm_monthly_budget_usd * Decimal(1_000_000)),
        user_daily_token_limit=settings.llm_user_daily_token_limit,
        webhook_url=webhook.get_secret_value() if webhook else None,
        free_fallback=fallback_configured(settings),
    )
