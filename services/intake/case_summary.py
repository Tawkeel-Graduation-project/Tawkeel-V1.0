"""Generate the structured case summary when intake ends (SCRUM-338).

The turn-by-turn agent fills each field from one answer at a time. When intake
ends, one more LLM call reads the whole conversation and proposes:

- a clean Arabic value for each of the 10 fields, each with evidence: short
  quotes copied from the client's own messages;
- a short overview paragraph for the lawyer.

As with the intake agent, the model only proposes and code decides:

- a value is changed or newly filled only if at least one of its quotes really
  appears in the client's messages (``services.intake.evidence``); otherwise
  the turn-by-turn value is kept and nothing is invented;
- a provided value is never dropped, and nothing becomes "provided" without
  supporting quotes;
- documents are also checked one by one against the client's words, so a
  real quote cannot carry an invented document (SCRUM-605);
- "nothing more to add" messages are not evidence, and placeholder or
  finish phrases («ليس لدي ما أضيفه», «لا يوجد») are never values (SCRUM-607);
- niche and urgency must be valid keys, and text is length-bounded.

If the model fails, a deterministic fallback keeps the turn-by-turn values.
Either way the legal articles cited in the client's chat are copied (never
generated) so the lawyer sees what the assistant referred to.

The result is stored at ``workflow.state["intake"]["case_summary"]``; the
field values stay at ``intake["fields"]``, where the client edits them.
Validation of values against the conversation is SCRUM-339.
"""

import copy
import json
import re
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from services.intake.agent import is_client_done
from services.intake.evidence import quote_in_messages
from services.intake.fields import (
    ALL_FIELDS,
    FIELD_DESCRIPTIONS,
    SUMMARY_MAX_LENGTH,
    FieldStatus,
    IntakeField,
    Urgency,
)
from services.intake.grounding import (
    add_documents,
    ground_documents,
    is_placeholder,
)
from services.intake.niches import NICHE_LABELS, parse_niche
from services.llm.models import LLMMessage
from services.llm.provider import BaseLLMProvider
from services.llm.structured import generate_structured
from services.security.trust import (
    CONVERSATION_HISTORY_TAG,
    INTAKE_STATE_TAG,
    TRUST_BOUNDARY_DIRECTIVE_EN,
    sanitize_untrusted_text,
    wrap_data_block,
    wrap_raw_block,
)

SUMMARY_VERSION = "intake-summary-v1"
OVERVIEW_MAX_CHARS = 1200
MAX_QUOTE_CHARS = 200
MAX_QUOTES_PER_FIELD = 3
MAX_CITED_ARTICLES = 10
# Transcript sent to the model: the latest turns, each truncated.
MAX_PROMPT_TURNS = 40
MAX_TURN_CHARS = 1000

CHAT_TAG = "client_chat"

# "Unknown"-style values are not facts: they stay "not provided".
_UNKNOWN_VALUE = re.compile(
    r"^(غير (معروف|محدد|مذكور|متأكد|معلوم|متوفر)|لا ?(أعرف|اعرف|يعرف|أتذكر)|"
    r"مش (عارف|معروف|فاكر|متأكد)|unknown|n/?a|none|null)[\s.!،]*$",
    re.IGNORECASE,
)


# --- what the model returns -------------------------------------------------


class FieldSummary(BaseModel):
    value: str | None = None
    evidence: list[str] = Field(default_factory=list, max_length=8)

    model_config = ConfigDict(extra="forbid")


class SummaryProposal(BaseModel):
    overview: str | None = None
    facts: FieldSummary = Field(default_factory=FieldSummary)
    niche: FieldSummary = Field(default_factory=FieldSummary)
    parties: FieldSummary = Field(default_factory=FieldSummary)
    key_dates: FieldSummary = Field(default_factory=FieldSummary)
    urgency: FieldSummary = Field(default_factory=FieldSummary)
    city: FieldSummary = Field(default_factory=FieldSummary)
    budget: FieldSummary = Field(default_factory=FieldSummary)
    documents: FieldSummary = Field(default_factory=FieldSummary)
    deadlines: FieldSummary = Field(default_factory=FieldSummary)
    preferred_times: FieldSummary = Field(default_factory=FieldSummary)

    model_config = ConfigDict(extra="forbid")


# --- prompt -----------------------------------------------------------------

SYSTEM_PROMPT = """You are Tawkeel's case-summary writer. A client in Egypt \
answered an intake assistant's questions so a lawyer can understand their \
problem. Write the structured summary the lawyer will read. You are NOT a \
lawyer: no legal advice, opinions, predictions or legal classification beyond \
the niche key.

You receive the client's earlier legal chat messages, the intake conversation, \
and draft values collected turn by turn. Return JSON:

1. For each field: "value" and "evidence".
   - "value": one clean Arabic value, close to the client's words. Merge \
corrections (the latest statement wins) and remove repetition. Use ONLY what \
the CLIENT said. Never invent names, dates, amounts, places or events. Never \
use the assistant's or the intake agent's words as facts.
   - If the client did not say it, or said they don't know, use null.
   - "evidence": 1 to 3 short quotes COPIED EXACTLY from the client's own \
messages (a few words each, max 200 characters) that support the value. No \
quote, no value.
   - "niche": exactly one key from the niche list. "urgency": exactly one of \
{urgency}.
2. "overview": 2 to 4 short Arabic sentences for the lawyer: who, what \
happened, when, and what the client needs. Only facts that appear in the \
field values. No advice. null if the facts are unknown.

Niche list (key: label):
{niches}

Fields (key: meaning):
{fields}"""


def build_system_prompt() -> str:
    niches = "\n".join(f"- {n.value}: {label}" for n, label in NICHE_LABELS.items())
    fields = "\n".join(f"- {f.value}: {FIELD_DESCRIPTIONS[f]}" for f in ALL_FIELDS)
    return (
        SYSTEM_PROMPT.format(
            urgency=", ".join(f'"{u.value}"' for u in Urgency),
            niches=niches,
            fields=fields,
        )
        + f"\n\n{TRUST_BOUNDARY_DIRECTIVE_EN}"
    )


def _turn_text(text: object) -> str:
    return str(text or "")[:MAX_TURN_CHARS]


def build_messages(
    intake: dict[str, Any], chat_messages: list[str]
) -> list[LLMMessage]:
    """Messages for the summary call. Untrusted data is in delimited blocks."""
    drafts = {
        key: {"status": entry["status"], "value": entry.get("value")}
        for key, entry in intake["fields"].items()
    }
    state_block = wrap_raw_block(
        INTAKE_STATE_TAG,
        sanitize_untrusted_text(
            json.dumps({"draft_fields": drafts}, ensure_ascii=False)
        ),
    )
    chat_block = wrap_raw_block(
        CHAT_TAG,
        "\n".join(
            wrap_data_block("turn", _turn_text(m), attributes={"role": "client"})
            for m in chat_messages
        ),
    )
    turns = intake.get("turns", [])[-MAX_PROMPT_TURNS:]
    history_block = wrap_raw_block(
        CONVERSATION_HISTORY_TAG,
        "\n".join(
            wrap_data_block(
                "turn",
                _turn_text(t.get("content")),
                attributes={"role": str(t.get("role", "unknown"))},
            )
            for t in turns
        ),
    )
    return [
        LLMMessage.system(build_system_prompt()),
        LLMMessage.user(f"{state_block}\n\n{chat_block}\n\n{history_block}"),
    ]


# --- inputs -----------------------------------------------------------------


def client_messages(intake: dict[str, Any], chat_messages: list[str]) -> list[str]:
    """Everything the client wrote: legal chat questions and intake answers.

    "Nothing more to add" messages (the «ليس لدي ما أضيفه» button, «خلاص»...)
    are left out: they answer no question, so they can't be evidence for a
    field (SCRUM-607).
    """
    answers = [
        str(t.get("content") or "")
        for t in intake.get("turns", [])
        if t.get("role") == "client"
    ]
    return [
        m for m in [*chat_messages, *answers] if m.strip() and not is_client_done(m)
    ]


def _first(citation: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = citation.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())[:500]
    return None


def cited_articles(context_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Legal sources the assistant cited in the client's chat, copied as-is.

    Only identifying metadata is kept (source, article, title); passage text
    is left out. Deduplicated, in order of first citation.
    """
    seen: set[tuple[str | None, str | None]] = set()
    articles: list[dict[str, Any]] = []
    for message in context_messages:
        if message.get("role") != "assistant":
            continue
        for citation in message.get("citations") or []:
            if not isinstance(citation, dict):
                continue
            entry = {
                "source_name": _first(citation, "sourceName", "source_name"),
                "article_number": _first(citation, "articleNumber", "article_number"),
                "title": _first(citation, "title"),
            }
            if not any(entry.values()):
                continue
            key = (entry["source_name"], entry["article_number"] or entry["title"])
            if key in seen:
                continue
            seen.add(key)
            articles.append(entry)
            if len(articles) >= MAX_CITED_ARTICLES:
                return articles
    return articles


# --- code decides -----------------------------------------------------------


def _clean_value(f: IntakeField, raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    if f is IntakeField.NICHE:
        niche = parse_niche(raw)
        return niche.value if niche is not None else None
    if f is IntakeField.URGENCY:
        text = raw.strip().lower()
        return text if text in {u.value for u in Urgency} else None
    text = " ".join(raw.split())
    if not text or len(text) > SUMMARY_MAX_LENGTH[f] or "\x00" in text:
        return None
    if _UNKNOWN_VALUE.match(text):
        return None
    # "None", "nothing more to add" and the like are not values (SCRUM-607).
    if is_placeholder(text) or is_client_done(text):
        return None
    return text


def _clean_quotes(raw: list[str]) -> list[str]:
    quotes: list[str] = []
    for q in raw:
        text = " ".join(str(q).split())
        if text and len(text) <= MAX_QUOTE_CHARS and text not in quotes:
            quotes.append(text)
    return quotes


def _clean_overview(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    text = " ".join(raw.split())
    if not text or len(text) > OVERVIEW_MAX_CHARS or "\x00" in text:
        return None
    if not any("؀" <= ch <= "ۿ" for ch in text):
        return None
    return text


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _meta(
    source: Literal["generated", "fallback"],
    *,
    overview: str | None,
    evidence: dict[str, list[str]],
    articles: list[dict[str, Any]],
    overrides: list[str],
) -> dict[str, Any]:
    return {
        "version": SUMMARY_VERSION,
        "source": source,
        "overview": overview,
        "evidence": evidence,
        "cited_articles": articles,
        "generated_at": _now(),
        # Fields the client changed in review: their evidence no longer applies.
        "client_edited": [],
        "overrides": overrides,
    }


def _close_missing(fields: dict[str, Any]) -> None:
    for key, entry in fields.items():
        if entry["status"] == FieldStatus.MISSING.value:
            fields[key] = {"status": FieldStatus.NOT_PROVIDED.value, "value": None}


def apply_proposal(
    intake: dict[str, Any],
    proposal: SummaryProposal,
    *,
    chat_messages: list[str],
    context_messages: list[dict[str, Any]],
) -> dict[str, Any]:
    """Merge a model proposal into a copy of ``intake`` under the rules above."""
    new = copy.deepcopy(intake)
    fields = new["fields"]
    sources = client_messages(intake, chat_messages)
    evidence: dict[str, list[str]] = {}
    overrides: list[str] = []

    for f in ALL_FIELDS:
        draft = fields[f.value]
        proposed: FieldSummary = getattr(proposal, f.value)
        quotes = _clean_quotes(proposed.evidence)
        supported = [q for q in quotes if quote_in_messages(q, sources)]
        if len(supported) < len(quotes):
            overrides.append(f"unsupported_quote:{f.value}")
        supported = supported[:MAX_QUOTES_PER_FIELD]
        value = _clean_value(f, proposed.value)
        provided = draft["status"] == FieldStatus.PROVIDED.value
        if proposed.value is not None and value is None:
            overrides.append(f"invalid_value:{f.value}")
        if f is IntakeField.DOCUMENTS and value is not None:
            # A real quote does not make every listed document real: keep only
            # the documents the client mentioned (SCRUM-605).
            mentioned = ground_documents(value, " ".join(sources))
            if mentioned is None:
                overrides.append(f"ungrounded:{f.value}")
            elif mentioned != value:
                overrides.append(f"ungrounded_part:{f.value}")
                if provided and draft.get("value"):
                    # The part cut may be a real document the model reworded:
                    # keep the turn-by-turn value and only add to it.
                    mentioned = add_documents(draft["value"], mentioned)
            value = mentioned

        if value is not None and supported:
            if value != draft.get("value"):
                overrides.append(f"{'rewrote' if provided else 'filled'}:{f.value}")
            fields[f.value] = {"status": FieldStatus.PROVIDED.value, "value": value}
            evidence[f.value] = supported
        elif provided:
            # Keep the turn-by-turn value: never drop or replace without support.
            if value is not None and value != draft.get("value"):
                overrides.append(f"kept_draft:{f.value}")
            if supported and value is None:
                evidence[f.value] = supported
    _close_missing(fields)

    new["case_summary"] = _meta(
        "generated",
        overview=_clean_overview(proposal.overview),
        evidence=evidence,
        articles=cited_articles(context_messages),
        overrides=overrides,
    )
    return new


def fallback_summary(
    intake: dict[str, Any],
    context_messages: list[dict[str, Any]],
    *,
    reason: str,
) -> dict[str, Any]:
    """The turn-by-turn values as the summary, without a model call."""
    new = copy.deepcopy(intake)
    _close_missing(new["fields"])
    new["case_summary"] = _meta(
        "fallback",
        overview=None,
        evidence={},
        articles=cited_articles(context_messages),
        overrides=[f"fallback:{reason}"],
    )
    return new


async def generate_case_summary(
    provider: BaseLLMProvider,
    intake: dict[str, Any],
    context_messages: list[dict[str, Any]],
) -> dict[str, Any]:
    """Return a copy of ``intake`` with cleaned fields and ``case_summary``.

    ``context_messages``: the legal chat carried into the intake. Only the
    client's messages there count as evidence; citations come from the
    assistant's answers. Never raises for model failures.
    """
    chat = [
        str(m.get("content") or "") for m in context_messages if m.get("role") == "user"
    ]
    result = await generate_structured(
        provider, build_messages(intake, chat), SummaryProposal
    )
    if not result.ok or result.value is None:
        return fallback_summary(intake, context_messages, reason="model_failed")
    return apply_proposal(
        intake,
        result.value,
        chat_messages=chat,
        context_messages=context_messages,
    )
