"""What the admin sees of LLM spend (SCRUM-484): per Cairo day and this month.

Money is returned as integer USD micros here; the API turns it into decimal
strings (``usage.micros_to_usd``).
"""

from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import LlmBudgetAlert, LlmUsage
from services.llm.usage import CAIRO, Meter, cairo_month

MAX_DAYS = 92
_TOTALS = (
    "calls",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cost_usd_micros",
    "estimated_calls",
)


class ReportRangeError(ValueError):
    """Bad date range (HTTP 422)."""


def _cairo_midnight_utc(day: date) -> datetime:
    local = datetime(day.year, day.month, day.day, tzinfo=CAIRO)
    return local.astimezone(UTC).replace(tzinfo=None)


def daily_usage(db: Session, first: date, last: date) -> list[dict[str, Any]]:
    """One entry per Cairo day in [first, last] (zeros included), with totals
    and ``by_purpose``."""
    if last < first:
        raise ReportRangeError("'to' must not be before 'from'")
    if (last - first).days + 1 > MAX_DAYS:
        raise ReportRangeError(f"At most {MAX_DAYS} days")
    day = func.date(
        func.timezone("Africa/Cairo", func.timezone("UTC", LlmUsage.created_at))
    )
    rows = db.execute(
        select(
            day.label("day"),
            LlmUsage.purpose,
            func.count().label("calls"),
            func.sum(LlmUsage.prompt_tokens).label("prompt_tokens"),
            func.sum(LlmUsage.completion_tokens).label("completion_tokens"),
            func.sum(LlmUsage.total_tokens).label("total_tokens"),
            func.sum(LlmUsage.cost_usd_micros).label("cost_usd_micros"),
            func.count().filter(LlmUsage.estimated).label("estimated_calls"),
        )
        .where(
            LlmUsage.created_at >= _cairo_midnight_utc(first),
            LlmUsage.created_at < _cairo_midnight_utc(last + timedelta(days=1)),
        )
        .group_by(day, LlmUsage.purpose)
    ).all()
    days: dict[date, dict[str, Any]] = {}
    current = first
    while current <= last:
        days[current] = {"date": current, **dict.fromkeys(_TOTALS, 0), "by_purpose": {}}
        current += timedelta(days=1)
    for row in rows:
        part = {key: int(getattr(row, key)) for key in _TOTALS}
        entry = days[row.day]
        entry["by_purpose"][row.purpose] = part
        for key, value in part.items():
            entry[key] += value
    return list(days.values())


def month_status(db: Session, meter: Meter) -> dict[str, Any]:
    """This Cairo month's spend against the budget, and the alerts fired."""
    month = cairo_month(meter.clock())
    spent = int(
        db.scalar(
            select(func.coalesce(func.sum(LlmUsage.cost_usd_micros), 0)).where(
                LlmUsage.created_at >= month.start, LlmUsage.created_at < month.end
            )
        )
    )
    budget = meter.monthly_budget_micros
    alerts = db.scalars(
        select(LlmBudgetAlert)
        .where(LlmBudgetAlert.month == month.key)
        .order_by(LlmBudgetAlert.threshold)
    ).all()
    return {
        "month": month.key,
        "spend_micros": spent,
        "budget_micros": budget,
        "percent": round(spent * 100 / budget, 2) if budget > 0 else None,
        "alerts": list(alerts),
        "user_daily_token_limit": meter.user_daily_token_limit,
    }
