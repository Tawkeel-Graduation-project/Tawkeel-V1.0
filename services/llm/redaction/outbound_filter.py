"""Outbound redaction filter + audit hook for SCRUM-483."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.audit.timeline import SYSTEM_ACTOR_ID
from services.llm.models import LLMMessage
from services.llm.outbound import OutboundCall, OutboundFilter
from services.llm.redaction.detector import Detector
from services.llm.redaction.detector_rules import RuleBasedDetector
from services.llm.redaction.filter import PlaceholderFilter, build_placeholder_filter
from services.llm.redaction.labels import entity_for_label
from services.llm.redaction.store import PlaceholderStore

logger = logging.getLogger(__name__)

RedactionAuditWriter = Callable[[list[str]], None]


def _default_audit_writer(
    session_factory: Callable[[], Any],
) -> RedactionAuditWriter:
    def _write(detected_kinds: list[str]) -> None:
        if not detected_kinds:
            return
        try:
            with session_factory() as session:
                log_event(
                    session,
                    actor_id=SYSTEM_ACTOR_ID,
                    action=AuditAction.LLM_PII_REDACTED,
                    after={"detected_kinds": list(detected_kinds)},
                )
                session.commit()
        except Exception as exc:
            logger.warning(
                "Could not persist redaction audit event (%s); kinds=%s",
                type(exc).__name__,
                detected_kinds,
            )

    return _write


class AuditingOutboundFilter(OutboundFilter):
    """Wraps ``PlaceholderFilter`` and audits removed entity kinds (never values)."""

    def __init__(
        self,
        inner: PlaceholderFilter,
        detector: Detector,
        audit_writer: RedactionAuditWriter | None = None,
    ) -> None:
        self._inner = inner
        self._detector = detector
        self._audit_writer = audit_writer

    def prepare(self, messages: list[LLMMessage]) -> OutboundCall:
        call = self._inner.prepare(messages)

        kinds: set[str] = set()
        for msg in messages:
            for span in self._detector.detect(msg.content):
                kinds.add(span.entity_type.value)

        # Also inspect placeholders created from prior scope entries if any.
        mapping = getattr(call, "_mapping", None)
        if isinstance(mapping, dict):
            for placeholder in mapping:
                inner_text = placeholder.strip("[]")
                label = inner_text.rsplit("_", 1)[0] if "_" in inner_text else ""
                entity = entity_for_label(label)
                if entity is not None:
                    kinds.add(entity.value)

        sorted_kinds = sorted(kinds)
        if sorted_kinds and self._audit_writer is not None:
            self._audit_writer(sorted_kinds)

        return call


def build_default_outbound_filter(
    *,
    session_factory: Callable[[], Any] | None = None,
    store: PlaceholderStore | None = None,
    audit_writer: RedactionAuditWriter | None = None,
) -> AuditingOutboundFilter:
    """Build the production/app ``OutboundFilter`` with SQL store & audit hook."""
    detector = RuleBasedDetector()
    if store is None and session_factory is None:
        from app.db.session import get_session_factory

        session_factory = get_session_factory()

    inner = build_placeholder_filter(
        detector, session_factory=session_factory, store=store
    )
    if audit_writer is None and session_factory is not None:
        audit_writer = _default_audit_writer(session_factory)

    return AuditingOutboundFilter(
        inner=inner,
        detector=detector,
        audit_writer=audit_writer,
    )
