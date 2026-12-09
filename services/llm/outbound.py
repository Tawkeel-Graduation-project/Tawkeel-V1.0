"""The single gate for text that leaves for an online model (SCRUM-526).

Client text must never reach an online provider without redaction. Every
OpenAI call goes through ``prepare_outbound``: the registered
``OutboundFilter`` redacts the outgoing messages and restores the reply, both
whole and streamed. The redaction itself is SCRUM-483 (not built yet), so by
default no filter is registered and online calls are refused, unless the
dev-only setting ``LLM_ALLOW_UNREDACTED=true`` lets text through unchanged.

To plug in redaction, register one filter at app startup, before the app
checks the LLM configuration (``app.main`` lifespan)::

    from services.llm.outbound import register_outbound_filter
    register_outbound_filter(MyRedactor())
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Protocol

from services.llm.exceptions import OutboundBlockedError
from services.llm.models import LLMMessage

logger = logging.getLogger(__name__)


class OutboundCall(Protocol):
    """One redacted call. Holds whatever state ``restore`` needs (placeholders)."""

    @property
    def messages(self) -> list[LLMMessage]:
        """The messages to send instead of the originals (already redacted)."""
        ...

    def restore(self, text: str) -> str:
        """The complete reply as the user should see it."""
        ...

    def restore_stream(self, deltas: Iterator[str]) -> Iterator[str]:
        """The streamed reply, piece by piece. May hold text back while a
        placeholder is split across pieces; must yield everything by the end."""
        ...


class OutboundFilter(Protocol):
    """Redacts every message before it leaves; one ``prepare`` per model call."""

    def prepare(self, messages: list[LLMMessage]) -> OutboundCall:
        """Redact ``messages`` (system, user and assistant). Raise to block the
        call: nothing is sent and the caller gets ``OutboundBlockedError``."""
        ...


_filter: OutboundFilter | None = None
_warned = False


def register_outbound_filter(outbound_filter: OutboundFilter | None) -> None:
    """Install the process-wide filter (None removes it)."""
    global _filter
    _filter = outbound_filter


def get_outbound_filter() -> OutboundFilter | None:
    return _filter


@dataclass(frozen=True)
class _Unfiltered:
    """Dev-only passthrough when LLM_ALLOW_UNREDACTED=true and no filter."""

    messages: list[LLMMessage]

    def restore(self, text: str) -> str:
        return text

    def restore_stream(self, deltas: Iterator[str]) -> Iterator[str]:
        yield from deltas


def check_outbound_ready(*, allow_unredacted: bool) -> None:
    """Fail unless a filter is registered or the dev override is on."""
    global _warned
    if _filter is not None:
        return
    if not allow_unredacted:
        raise OutboundBlockedError(
            "LLM_PROVIDER=openai needs a redaction filter "
            "(services.llm.outbound.register_outbound_filter, SCRUM-483). "
            "For local development only, set LLM_ALLOW_UNREDACTED=true."
        )
    if not _warned:
        _warned = True
        logger.warning(
            "!!! LLM_ALLOW_UNREDACTED=true: client text is sent to the online "
            "model WITHOUT redaction. Development only, never in production. !!!"
        )


def prepare_outbound(
    messages: list[LLMMessage], *, allow_unredacted: bool
) -> OutboundCall:
    """The call to send: filtered, or unchanged under the dev override."""
    check_outbound_ready(allow_unredacted=allow_unredacted)
    if _filter is None:
        return _Unfiltered(list(messages))
    try:
        return _filter.prepare(list(messages))
    except Exception as exc:
        logger.warning("Outbound filter blocked a call: %s", type(exc).__name__)
        raise OutboundBlockedError("The outbound filter blocked the call") from exc
