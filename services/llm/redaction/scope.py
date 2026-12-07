"""Which conversation or case a model call belongs to (SCRUM-532).

``prepare_outbound`` gets only the messages, so the caller says whose call it
is by wrapping it::

    with redaction_scope("conversation", conversation_id):
        await answer_question(...)

    # or for a coroutine awaited later / run as a task:
    outcome = await in_redaction_scope("conversation", conversation_id, coro)
    task = asyncio.create_task(
        coro, context=redaction_context("conversation", conversation_id)
    )

The scope is a ``ContextVar``: ``asyncio.to_thread`` and new tasks see it,
other conversations never do. ``loop.run_in_executor`` does NOT copy it: code
that runs a model call there must use ``contextvars.copy_context().run``.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Iterator
from contextlib import contextmanager
from contextvars import Context, ContextVar, copy_context
from dataclasses import dataclass
from typing import Literal, TypeVar

ScopeType = Literal["conversation", "case"]
SCOPE_TYPES: tuple[str, ...] = ("conversation", "case")

T = TypeVar("T")


@dataclass(frozen=True)
class RedactionScope:
    scope_type: ScopeType
    scope_id: uuid.UUID

    def __post_init__(self) -> None:
        if self.scope_type not in SCOPE_TYPES:
            raise ValueError(f"unknown redaction scope type: {self.scope_type!r}")
        if not isinstance(self.scope_id, uuid.UUID):
            raise TypeError("scope_id must be a UUID")


_current: ContextVar[RedactionScope | None] = ContextVar(
    "redaction_scope", default=None
)


def current_scope() -> RedactionScope | None:
    return _current.get()


@contextmanager
def redaction_scope(scope_type: ScopeType, scope_id: uuid.UUID) -> Iterator[None]:
    """Model calls inside the block share this conversation's/case's placeholders."""
    token = _current.set(RedactionScope(scope_type, scope_id))
    try:
        yield
    finally:
        _current.reset(token)


def redaction_context(scope_type: ScopeType, scope_id: uuid.UUID) -> Context:
    """A copy of the current context with the scope set, for
    ``asyncio.create_task(coro, context=...)`` or ``context.run(fn)``."""
    context = copy_context()
    context.run(_current.set, RedactionScope(scope_type, scope_id))
    return context


def scope_for(
    *, case_id: uuid.UUID | None, conversation_id: uuid.UUID | None
) -> RedactionScope | None:
    """The case's scope once there is a case, else the conversation's."""
    if case_id is not None:
        return RedactionScope("case", case_id)
    if conversation_id is not None:
        return RedactionScope("conversation", conversation_id)
    return None


async def in_scope(scope: RedactionScope | None, awaitable: Awaitable[T]) -> T:
    """Await ``awaitable`` inside ``scope`` (None: no scope, see the filter)."""
    token = _current.set(scope)
    try:
        return await awaitable
    finally:
        _current.reset(token)


async def in_redaction_scope(
    scope_type: ScopeType, scope_id: uuid.UUID, awaitable: Awaitable[T]
) -> T:
    """Await ``awaitable`` inside ``redaction_scope``."""
    with redaction_scope(scope_type, scope_id):
        return await awaitable
