"""Schemas for admin endpoints."""

from datetime import date

from pydantic import BaseModel, Field

from app.core.timestamps import UTCDateTime
from app.lawyer.schemas import LawyerProfileResponse


class AdminLawyerResponse(LawyerProfileResponse):
    """A lawyer profile as an admin sees it: the lawyer's own view plus how to
    reach them and when they registered."""

    email: str
    created_at: UTCDateTime


# --- LLM usage (SCRUM-484). Money is a decimal string in USD, 6 places. -------


class UsageTotals(BaseModel):
    calls: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: str
    estimated_calls: int


class UsageDay(UsageTotals):
    date: date
    by_purpose: dict[str, UsageTotals]


class DailyUsageResponse(BaseModel):
    timezone: str
    from_: date = Field(serialization_alias="from")
    to: date
    days: list[UsageDay]


class BudgetAlertResponse(BaseModel):
    threshold: int
    spend_usd: str
    budget_usd: str
    fired_at: UTCDateTime


class UsageStatusResponse(BaseModel):
    month: str
    timezone: str
    spend_usd: str
    budget_usd: str
    # None when no monthly budget is set.
    percent: float | None
    alerts_fired: list[BudgetAlertResponse]
    user_daily_token_limit: int
