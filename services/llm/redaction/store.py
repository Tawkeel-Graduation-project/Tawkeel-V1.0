"""Where placeholder mappings live (SCRUM-532).

``SqlPlaceholderStore`` keeps them in ``redaction_placeholders`` on our own
server; each read or write uses its own short session (like
``services.llm.ledger``), so a mapping is kept even when the request's
transaction rolls back, and no transaction is held during the model call.

Every real value goes into the database through ``_seal`` and comes out
through ``_open``. SCRUM-534 (encrypting the mapping) only has to change those
two functions; nothing else reads or writes ``original_value``.
"""

from __future__ import annotations

import re
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from services.llm.redaction.crypto import open_value, seal_value
from services.llm.redaction.labels import EntityType, placeholder_for
from services.llm.redaction.normalize import normalize
from services.llm.redaction.scope import RedactionScope

_NUMBER = re.compile(r"_(\d+)\]$")
_INSERT_ATTEMPTS = 5


@dataclass(frozen=True)
class StoredPlaceholder:
    entity_type: EntityType
    placeholder: str  # canonical, e.g. "[شخص_1]"
    value: str  # the real value, in the clear (only ever in memory)
    lookup_key: str


def placeholder_number(placeholder: str) -> int:
    match = _NUMBER.search(placeholder)
    return int(match.group(1)) if match else 0


class PlaceholderStore(Protocol):
    def load(self, scope: RedactionScope) -> list[StoredPlaceholder]:
        """Every placeholder of the conversation/case."""
        ...

    def get_or_create(
        self,
        scope: RedactionScope,
        entity_type: EntityType,
        value: str,
        lookup_key: str,
    ) -> StoredPlaceholder:
        """The placeholder for this value, numbering a new one if needed."""
        ...


# --- the one place values are sealed and opened (SCRUM-534) ------------------


def _seal(value: str) -> str:
    """Encrypt ``original_value`` before storing in PostgreSQL (SCRUM-534)."""
    return seal_value(value)


def _open(stored: str) -> str:
    """Decrypt ``original_value`` read from PostgreSQL (SCRUM-534)."""
    return open_value(stored)


# --- stores ---------------------------------------------------------------------


class InMemoryPlaceholderStore:
    """A mapping in this process only: tests, and calls with no scope."""

    def __init__(self) -> None:
        self._rows: dict[RedactionScope, list[StoredPlaceholder]] = {}
        self._lock = threading.Lock()

    def load(self, scope: RedactionScope) -> list[StoredPlaceholder]:
        with self._lock:
            return list(self._rows.get(scope, []))

    def get_or_create(
        self,
        scope: RedactionScope,
        entity_type: EntityType,
        value: str,
        lookup_key: str,
    ) -> StoredPlaceholder:
        target_norm = normalize(entity_type, value)
        with self._lock:
            rows = self._rows.setdefault(scope, [])
            for row in rows:
                if row.entity_type is entity_type and (
                    row.lookup_key == lookup_key
                    or normalize(entity_type, row.value) == target_norm
                ):
                    return row
            number = 1 + max(
                (
                    placeholder_number(r.placeholder)
                    for r in rows
                    if r.entity_type is entity_type
                ),
                default=0,
            )
            row = StoredPlaceholder(
                entity_type, placeholder_for(entity_type, number), value, lookup_key
            )
            rows.append(row)
            return row


class SqlPlaceholderStore:
    """``redaction_placeholders`` in PostgreSQL."""

    def __init__(self, session_factory: Callable[[], Any]) -> None:
        self._session = session_factory

    @staticmethod
    def _row(row: Any) -> StoredPlaceholder:
        return StoredPlaceholder(
            EntityType(row.entity_type),
            row.placeholder,
            _open(row.original_value),
            row.lookup_key,
        )

    def load(self, scope: RedactionScope) -> list[StoredPlaceholder]:
        from sqlalchemy import select

        from app.db.models import RedactionPlaceholder as R

        with self._session() as s:
            rows = s.scalars(
                select(R)
                .where(R.scope_type == scope.scope_type, R.scope_id == scope.scope_id)
                .order_by(R.created_at, R.placeholder)
            ).all()
            return [self._row(r) for r in rows]

    def get_or_create(
        self,
        scope: RedactionScope,
        entity_type: EntityType,
        value: str,
        lookup_key: str,
    ) -> StoredPlaceholder:
        from sqlalchemy import select
        from sqlalchemy.dialects.postgresql import insert

        from app.db.models import RedactionPlaceholder as R

        in_scope = (R.scope_type == scope.scope_type, R.scope_id == scope.scope_id)
        target_norm = normalize(entity_type, value)
        # Two turns of one conversation can race: the unique keys decide, and
        # the loser reads the winner's row or takes the next number.
        for _ in range(_INSERT_ATTEMPTS):
            with self._session() as s:
                row = s.scalar(
                    select(R).where(
                        *in_scope,
                        R.entity_type == entity_type.value,
                        R.lookup_key == lookup_key,
                    )
                )
                if row is not None:
                    return self._row(row)
                existing_rows = s.scalars(
                    select(R).where(*in_scope, R.entity_type == entity_type.value)
                ).all()
                for candidate in existing_rows:
                    opened = self._row(candidate)
                    if normalize(entity_type, opened.value) == target_norm:
                        return opened
                taken = [r.placeholder for r in existing_rows]
                number = 1 + max((placeholder_number(p) for p in taken), default=0)
                placeholder = placeholder_for(entity_type, number)
                result = s.execute(
                    insert(R)
                    .values(
                        id=uuid.uuid4(),
                        scope_type=scope.scope_type,
                        scope_id=scope.scope_id,
                        entity_type=entity_type.value,
                        placeholder=placeholder,
                        original_value=_seal(value),
                        lookup_key=lookup_key,
                    )
                    .on_conflict_do_nothing()
                )
                s.commit()
                if result.rowcount == 1:
                    return StoredPlaceholder(
                        entity_type, placeholder, value, lookup_key
                    )
        raise RuntimeError("could not store a redaction placeholder")
