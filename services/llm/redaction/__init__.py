"""Placeholders for client identifiers sent to an online model (SCRUM-532/533).

See ``services.llm.redaction.filter``. Detection is SCRUM-483, encrypting the
stored mapping SCRUM-534, deleting it with the conversation SCRUM-560.
"""

from services.llm.redaction.detector import Detector, Span
from services.llm.redaction.filter import (
    PlaceholderCall,
    PlaceholderFilter,
    build_placeholder_filter,
)
from services.llm.redaction.labels import LABELS, EntityType
from services.llm.redaction.scope import (
    RedactionScope,
    current_scope,
    in_redaction_scope,
    redaction_context,
    redaction_scope,
)
from services.llm.redaction.store import (
    InMemoryPlaceholderStore,
    PlaceholderStore,
    SqlPlaceholderStore,
)

__all__ = [
    "LABELS",
    "Detector",
    "EntityType",
    "InMemoryPlaceholderStore",
    "PlaceholderCall",
    "PlaceholderFilter",
    "PlaceholderStore",
    "RedactionScope",
    "Span",
    "SqlPlaceholderStore",
    "build_placeholder_filter",
    "current_scope",
    "in_redaction_scope",
    "redaction_context",
    "redaction_scope",
]
