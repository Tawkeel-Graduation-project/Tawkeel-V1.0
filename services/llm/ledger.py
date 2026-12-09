"""The PostgreSQL usage ledger (SCRUM-484), see ``services.llm.usage``.

Each write uses its own short session from ``session_factory``, never the
request's: a row is kept even when the request's transaction rolls back,
because the tokens were spent anyway.
"""

import uuid
from collections.abc import Callable
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db.models import LlmBudgetAlert, LlmUsage
from services.llm.usage import UsageContext, UsageEntry


class SqlLedger:
    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session = session_factory

    def spent_micros(self, start: datetime, end: datetime) -> int:
        with self._session() as s:
            return int(
                s.scalar(
                    select(func.coalesce(func.sum(LlmUsage.cost_usd_micros), 0)).where(
                        LlmUsage.created_at >= start, LlmUsage.created_at < end
                    )
                )
            )

    def tokens_used(self, context: UsageContext, start: datetime, end: datetime) -> int:
        if context.user_id is not None:
            owner = LlmUsage.user_id == context.user_id
        elif context.guest_session_id:
            owner = LlmUsage.guest_session_id == context.guest_session_id
        else:
            return 0
        with self._session() as s:
            return int(
                s.scalar(
                    select(func.coalesce(func.sum(LlmUsage.total_tokens), 0)).where(
                        owner, LlmUsage.created_at >= start, LlmUsage.created_at < end
                    )
                )
            )

    def record(self, entry: UsageEntry) -> None:
        with self._session() as s:
            s.add(
                LlmUsage(
                    user_id=entry.context.user_id,
                    guest_session_id=entry.context.guest_session_id,
                    provider=entry.provider,
                    model=entry.model,
                    purpose=entry.context.purpose,
                    prompt_tokens=entry.prompt_tokens,
                    completion_tokens=entry.completion_tokens,
                    total_tokens=entry.total_tokens,
                    cost_usd_micros=entry.cost_usd_micros,
                    estimated=entry.estimated,
                    outcome=entry.outcome,
                    created_at=entry.created_at,
                )
            )
            s.commit()

    def claim_alert(
        self,
        month: str,
        threshold: int,
        spend_micros: int,
        budget_micros: int,
    ) -> bool:
        with self._session() as s:
            new_id = s.scalar(
                insert(LlmBudgetAlert)
                .values(
                    id=uuid.uuid4(),
                    month=month,
                    threshold=threshold,
                    spend_usd_micros=spend_micros,
                    budget_usd_micros=budget_micros,
                )
                .on_conflict_do_nothing(constraint="uq_llm_budget_alerts_month")
                .returning(LlmBudgetAlert.id)
            )
            if new_id is None:
                s.rollback()
                return False
            s.commit()
            return True
