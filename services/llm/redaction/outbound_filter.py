"""Outbound redaction filter + audit hook for SCRUM-483."""

from __future__ import annotations

import uuid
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
from services.llm.redaction.scope import RedactionScope, current_scope
from services.llm.redaction.store import PlaceholderStore

RedactionAuditWriter = Callable[[list[str]], None]


def _resolve_actor_id(session: Any, scope: RedactionScope | None) -> uuid.UUID:
    """Resolve the owning user for the active redaction scope, else SYSTEM_ACTOR_ID."""
    if scope is None:
        return SYSTEM_ACTOR_ID

    from sqlalchemy import select

    from app.db.models import Case, Conversation, LawyerProfile, User

    candidate: uuid.UUID | None = None
    if scope.scope_type == "conversation":
        candidate = session.scalar(
            select(Conversation.user_id).where(Conversation.id == scope.scope_id)
        )
    elif scope.scope_type == "case":
        candidate = session.scalar(
            select(LawyerProfile.user_id)
            .join(Case, Case.lawyer_id == LawyerProfile.id)
            .where(Case.id == scope.scope_id)
        )

    if candidate is not None:
        exists = session.scalar(select(User.id).where(User.id == candidate))
        if exists is not None:
            return candidate
    return SYSTEM_ACTOR_ID


def _default_audit_writer(
    session_factory: Callable[[], Any],
) -> RedactionAuditWriter:
    """Persist ``llm.pii_redacted`` events; errors propagate (fail-closed)."""

    def _write(detected_kinds: list[str]) -> None:
        if not detected_kinds:
            return
        scope = current_scope()
        case_id = scope.scope_id if scope and scope.scope_type == "case" else None
        with session_factory() as session:
            actor_id = _resolve_actor_id(session, scope)
            log_event(
                session,
                actor_id=actor_id,
                action=AuditAction.LLM_PII_REDACTED,
                case_id=case_id,
                after={"detected_kinds": list(detected_kinds)},
            )
            session.commit()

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
        """Redact PII and record removed kinds; raises if store or audit fails."""
        call = self._inner.prepare(messages)

        kinds: set[str] = set()
        values = getattr(call, "values", None)
        if isinstance(values, dict):
            for placeholder in values:
                if any(placeholder in m.content for m in call.messages):
                    inner_text = placeholder.strip("[]")
                    label = inner_text.rsplit("_", 1)[0] if "_" in inner_text else ""
                    entity = entity_for_label(label)
                    if entity is not None:
                        kinds.add(entity.value)
        else:
            for msg in messages:
                for span in self._detector.detect(msg.content):
                    kinds.add(span.entity_type.value)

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
