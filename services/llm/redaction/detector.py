"""What finds identifiers in text: pluggable, not built here (SCRUM-483).

``PlaceholderFilter`` takes any ``Detector``. Tests use a fake one that finds
fixed strings; the real detector is SCRUM-483.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from services.llm.redaction.labels import EntityType


@dataclass(frozen=True)
class Span:
    """One identifier: ``text == source[start:end]``."""

    entity_type: EntityType
    start: int
    end: int
    text: str
    store_value: bool = True


class Detector(Protocol):
    def detect(self, text: str) -> list[Span]:
        """Every identifier in ``text``. Spans may overlap (the longest wins)."""
        ...
