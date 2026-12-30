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
_LABEL_MARKS = re.compile(
    r"[\u064b-\u065f\u0670\u0640\u200b-\u200f\u061c\ufeff\u202a-\u202e\u2060\u2066-\u2069]"
)


def fold_label(text: str) -> str:
    """Fold Arabic variants in placeholder labels (آ/أ/إ->ا, ة->ه, ى->ي)."""
    return _LABEL_MARKS.sub("", text).translate(_LABEL_FOLD)


_BY_LABEL = {
    fold_label(entry.label.replace("_", "")): entity for entity, entry in LABELS.items()
}
# Accept neutral-word forms with "رقم_" prefix (e.g. "[رقم_الهاتف_1]",
# "[رقم_الآيبان_1]") so LLM variations restore cleanly instead of partially
# matching "الهاتف_1]".
_LABEL_ALIASES: tuple[tuple[str, EntityType], ...] = (
    ("رقم_هاتف", EntityType.PHONE),
    ("رقم_آيبان", EntityType.IBAN),
)
for _alias, _entity in _LABEL_ALIASES:
    _BY_LABEL[fold_label(_alias.replace("_", ""))] = _entity


def placeholder_for(entity_type: EntityType, number: int) -> str:
    """``[شخص_1]``: the canonical form stored and sent to the model."""
    return f"[{LABELS[entity_type].label}_{number}]"


def _strip_al(part: str) -> str:
    folded = fold_label(part)
    if folded.startswith("ال") and len(folded) > 2:
        return folded[2:]
    return folded


def entity_for_label(label: str) -> EntityType | None:
    """The type of a label as written (spaces, diacritics, ال, and variants)."""
    parts = [p for p in label.replace("_", " ").split() if p]
    if not parts:
        return None
    joined = "".join(fold_label(p) for p in parts)
    hit = _BY_LABEL.get(joined)
    if hit is not None:
        return hit
    return _BY_LABEL.get("".join(_strip_al(p) for p in parts))


def neutral_word(entity_type: EntityType) -> str:
    return LABELS[entity_type].neutral
