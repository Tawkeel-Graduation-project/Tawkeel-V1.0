"""An in-memory ``UsageLedger`` for tests (SCRUM-484); same rules as SqlLedger."""

import threading
from datetime import datetime

from services.llm.usage import UsageContext, UsageEntry


class InMemoryLedger:
    def __init__(self) -> None:
        self.entries: list[UsageEntry] = []
        self.alerts: dict[tuple[str, int], dict] = {}
        self._lock = threading.Lock()

    def spent_micros(self, start: datetime, end: datetime) -> int:
        return sum(
            e.cost_usd_micros for e in self.entries if start <= e.created_at < end
        )

    def tokens_used(self, context: UsageContext, start: datetime, end: datetime) -> int:
        def mine(e: UsageEntry) -> bool:
            if context.user_id is not None:
                return e.context.user_id == context.user_id
            return bool(context.guest_session_id) and (
                e.context.guest_session_id == context.guest_session_id
            )

        return sum(
            e.total_tokens
            for e in self.entries
            if mine(e) and start <= e.created_at < end
        )

    def record(self, entry: UsageEntry) -> None:
        with self._lock:
            self.entries.append(entry)

    def claim_alert(
        self,
        month: str,
        threshold: int,
        spend_micros: int,
        budget_micros: int,
    ) -> bool:
        with self._lock:
            if (month, threshold) in self.alerts:
                return False
            self.alerts[month, threshold] = {
                "spend": spend_micros,
                "budget": budget_micros,
            }
            return True
