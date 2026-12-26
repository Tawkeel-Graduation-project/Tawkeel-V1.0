"""The one table of identifier types: placeholder label and neutral word.

A value of type ``PERSON`` becomes ``[شخص_1]``, ``[شخص_2]``, ... in the text
sent to the model (SCRUM-532). When the model writes a placeholder this
conversation never had, the user sees the neutral word instead (SCRUM-533):
a placeholder is never shown.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum


class EntityType(StrEnum):
    PERSON = "person"
    PHONE = "phone"
    NATIONAL_ID = "national_id"
    EMAIL = "email"
    ADDRESS = "address"
    CASE_NUMBER = "case_number"
    IBAN = "iban"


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
    EntityType.CASE_NUMBER: EntityLabel("رقم_قضية", "رقم القضية"),
    EntityType.IBAN: EntityLabel("آيبان", "رقم الآيبان"),
}

_LABEL_FOLD = str.maketrans(
    {"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي"}
)
_LABEL_MARKS = re.compile(r"[\u064b-\u065f\u0670\u0640]")


def fold_label(text: str) -> str:
    """Fold Arabic variants in placeholder labels (آ/أ/إ->ا, ة->ه, ى->ي)."""
    return _LABEL_MARKS.sub("", text).translate(_LABEL_FOLD)


_BY_LABEL = {
    fold_label(entry.label.replace("_", "")): entity for entity, entry in LABELS.items()
}


def placeholder_for(entity_type: EntityType, number: int) -> str:
    """``[شخص_1]``: the canonical form stored and sent to the model."""
    return f"[{LABELS[entity_type].label}_{number}]"


def entity_for_label(label: str) -> EntityType | None:
    """The type of a label as written (spaces and Arabic variants accepted)."""
    return _BY_LABEL.get(fold_label("".join(label.replace("_", " ").split())))


def neutral_word(entity_type: EntityType) -> str:
    return LABELS[entity_type].neutral
