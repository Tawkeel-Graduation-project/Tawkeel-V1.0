"""Prompt for the intake agent (SCRUM-335).

The model only *reads*: it proposes field values from the client's message.
It never writes questions (the code asks, with fixed plain-Arabic questions).
Code in ``services.intake.agent`` validates and may override every proposal.
"""

import json
from typing import Any

from services.intake.fields import (
    ALL_FIELDS,
    FIELD_DESCRIPTIONS,
    Urgency,
)
from services.intake.niches import NICHE_LABELS
from services.llm.models import LLMMessage
from services.security.trust import (
    CLIENT_MESSAGE_TAG,
    CONVERSATION_HISTORY_TAG,
    INTAKE_STATE_TAG,
    TRUST_BOUNDARY_DIRECTIVE_EN,
    sanitize_untrusted_text,
    wrap_data_block,
    wrap_raw_block,
)

# Recent turns sent to the model; short to keep CPU models fast (SCRUM-458).
MAX_PROMPT_TURNS = 6

CLIENT_MESSAGE_OPEN = f"<{CLIENT_MESSAGE_TAG}>"
CLIENT_MESSAGE_CLOSE = f"</{CLIENT_MESSAGE_TAG}>"
CONVERSATION_HISTORY_OPEN = f"<{CONVERSATION_HISTORY_TAG}>"
CONVERSATION_HISTORY_CLOSE = f"</{CONVERSATION_HISTORY_TAG}>"
INTAKE_STATE_OPEN = f"<{INTAKE_STATE_TAG}>"
INTAKE_STATE_CLOSE = f"</{INTAKE_STATE_TAG}>"

SYSTEM_PROMPT = """You read messages from a client in Egypt who wants a \
lawyer, and you fill in a form for the lawyer. You do NOT talk to the client \
and you do NOT write questions: the app asks the questions. You are not a \
lawyer: never give legal advice, opinions or predictions.

Each turn you receive the fields filled so far, which field the app just asked \
about, the recent conversation, and the client's latest message. Return JSON \
with two keys:

1. "fields": every field the client's latest message gives new or corrected \
information for, not only the field the app asked about. One message often \
answers several fields: a description of what happened usually also names the \
parties and when it happened. A short answer belongs to the field the app just \
asked about. Leave every field the latest message says nothing new about null: \
do not repeat values from the current fields.
   - Use ONLY what the client said in the latest message. Never invent names, \
dates, amounts or places, and never copy anything from the example below. \
Never copy facts from the legal assistant's earlier answers.
   - If the client did not mention a field, it is null. Never write "لا يوجد", \
"غير معروف" or similar for a field the client did not talk about.
   - Write values in Arabic, close to the client's words. Only "niche" and \
"urgency" use the English keys below.
   - "key_dates": WHEN something happened. Relative times are complete \
answers; keep them in the client's words: "من ٣ ايام" -> "منذ ٣ أيام", \
"امبارح" -> "أمس", "الشهر اللي فات", "من سنتين", also when the client adds \
"مش فاكر التاريخ بالظبط". A duration is NOT a date: in "اخدت اجازة اسبوع" or \
"اشتغلت هناك سنتين" the time is how long, not when, so key_dates stays null.
   - "niche": the client never chooses this. As soon as you know what happened, \
give the closest key from the niche list. Use "unsure" only if the facts do \
not point to any niche.
   - "urgency": exactly one of "urgent" (days), "soon" (weeks), "normal" (no \
hurry), only when the client says how urgent it is ("مستعجل" -> "urgent", \
"مش مستعجل" -> "normal").
   - Put each piece of information in its own field: how urgent it is \
("عاجل خلال أيام") goes to "urgency", never to "preferred_times"; money or a \
budget goes to "budget", never to "documents"; "documents" lists papers only.
2. "declined": a field key ONLY if the client clearly says they don't know or \
won't share THAT field ("مش عارف", "مش متأكد", "مش عايز أقول"). Never decline a \
field the client gave any information about.

Example (the values come from this example only). Fields so far: all missing. \
Client: "صاحب الشغل رفدني من غير إنذار من أسبوعين ومش فاكر التاريخ بالظبط". \
Output:
{{"fields": {{"facts": "فصلني صاحب العمل دون إنذار", "parties": "صاحب العمل \
(صاحب الشغل)", "key_dates": "منذ أسبوعين", "niche": "labor"}}, "declined": []}}

Niche list (key: label):
{niches}

Fields (key: meaning):
{fields}"""


def build_system_prompt() -> str:
    niches = "\n".join(f"- {n.value}: {label}" for n, label in NICHE_LABELS.items())
    fields = "\n".join(f"- {f.value}: {FIELD_DESCRIPTIONS[f]}" for f in ALL_FIELDS)
    return (
        SYSTEM_PROMPT.format(
            niches=niches,
            fields=fields,
        )
        + f"\nUrgency values: {', '.join(u.value for u in Urgency)}"
        + f"\n\n{TRUST_BOUNDARY_DIRECTIVE_EN}"
    )


def _format_turns(turns: list[dict[str, Any]]) -> str:
    """Wrap recent turns in ``<turn>`` tags inside ``<conversation_history>``."""
    turn_blocks = [
        wrap_data_block(
            "turn",
            str(t.get("content", "")),
            attributes={"role": str(t.get("role", "unknown"))},
        )
        for t in turns[-MAX_PROMPT_TURNS:]
    ]
    return wrap_raw_block(CONVERSATION_HISTORY_TAG, "\n".join(turn_blocks))


def build_messages(
    fields: dict[str, dict[str, Any]],
    turns: list[dict[str, Any]],
    client_text: str,
    *,
    last_target: str | None,
) -> list[LLMMessage]:
    """Messages for one agent step. Untrusted data is enclosed in delimited blocks."""
    state_json = json.dumps(
        {
            "current_fields": fields,
            "last_question_was_about": last_target,
        },
        ensure_ascii=False,
    )
    state_block = wrap_raw_block(INTAKE_STATE_TAG, sanitize_untrusted_text(state_json))
    history_block = _format_turns(turns)
    client_block = wrap_data_block(CLIENT_MESSAGE_TAG, client_text)

    user_content = f"{state_block}\n\n{history_block}\n\n{client_block}"
    return [
        LLMMessage.system(build_system_prompt()),
        LLMMessage.user(user_content),
    ]
