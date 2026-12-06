"""The one table of identifier types: placeholder label and neutral word.

A value of type ``PERSON`` becomes ``[شخص_1]``, ``[شخص_2]``, ... in the text
sent to the model (SCRUM-532). When the model writes a placeholder this
conversation never had, the user sees the neutral word instead (SCRUM-533):
a placeholder is never shown.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class EntityType(StrEnum):
    PERSON = "person"
    PHONE = "phone"
    NATIONAL_ID = "national_id"
    EMAIL = "email"
    ADDRESS = "address"


@dataclass(frozen=True)
class EntityLabel:
    label: str  # inside the brackets, before the number
    neutral: str  # shown for a placeholder with no known value


LABELS: dict[EntityType, EntityLabel] = {
    EntityType.PERSON: EntityLabel("شخص", "الشخص"),
    EntityType.PHONE: EntityLabel("هاتف", "رقم الهاتف"),
    EntityType.NATIONAL_ID: EntityLabel("رقم_قومي", "الرقم القومي"),
    EntityType.EMAIL: EntityLabel("بريد", "البريد الإلكتروني"),
    EntityType.ADDRESS: EntityLabel("عنوان", "العنوان"),
}

_BY_LABEL = {entry.label.replace("_", ""): entity for entity, entry in LABELS.items()}


def placeholder_for(entity_type: EntityType, number: int) -> str:
    """``[شخص_1]``: the canonical form stored and sent to the model."""
    return f"[{LABELS[entity_type].label}_{number}]"


def entity_for_label(label: str) -> EntityType | None:
    """The type of a label as the model wrote it (spaces for ``_`` accepted)."""
    return _BY_LABEL.get("".join(label.replace("_", " ").split()))


def neutral_word(entity_type: EntityType) -> str:
    return LABELS[entity_type].neutral
