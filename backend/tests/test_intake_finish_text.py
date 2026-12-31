"""The «ليس لدي ما أضيفه» button is never saved as an answer (SCRUM-607).

SCRUM-442 walkthrough: the budget question was pending, the client clicked
«ليس لدي ما أضيفه», and the summary showed that text as the budget. The turn
itself stored nothing (the agent skips the model for a finish message); the
summary model then proposed the button text as the budget and quoted it, and
the quote was found in the client's messages, so it was accepted.

Two guards: "nothing more to add" messages are not evidence, and finish or
placeholder phrases are never accepted as summary values.
"""

import json

import pytest
from services.intake.agent import CLIENT_FINISH_TEXT, new_intake_state, run_turn
from services.intake.case_summary import (
    SummaryProposal,
    apply_proposal,
    client_messages,
)
from services.intake.fields import IntakeField
from services.llm.providers.mock import MockLLMProvider

F = IntakeField
STORY = "اترفدت من الشغل من غير إنذار وصاحب الشغل مش راضي يديني مستحقاتي"


def intake_asking_budget() -> dict:
    """Facts given, the budget question asked, then the finish button."""
    intake = new_intake_state()
    intake["fields"]["facts"] = {"status": "provided", "value": STORY}
    intake["turns"] = [
        {"role": "agent", "content": "احكيلي", "field": "facts", "at": "t"},
        {"role": "client", "content": STORY, "field": None, "at": "t"},
        {"role": "agent", "content": "ميزانيتك كام؟", "field": "budget", "at": "t"},
        {"role": "client", "content": CLIENT_FINISH_TEXT, "field": None, "at": "t"},
    ]
    return intake


def summarize(intake: dict, **fields) -> dict:
    proposal = SummaryProposal.model_validate(
        {
            "overview": None,
            **{k: {"value": v[0], "evidence": v[1]} for k, v in fields.items()},
        }
    )
    return apply_proposal(intake, proposal, chat_messages=[], context_messages=[])


# --- the replayed walkthrough --------------------------------------------------


def test_button_text_is_not_saved_as_the_budget() -> None:
    out = summarize(
        intake_asking_budget(),
        budget=("ليس لدي ما أضيفه", [CLIENT_FINISH_TEXT]),
    )
    assert out["fields"]["budget"] == {"status": "not_provided", "value": None}
    assert "budget" not in out["case_summary"]["evidence"]


@pytest.mark.parametrize("value", ["ليس لدي ما أضيفه", "خلاص كده", "لا يوجد", "مفيش"])
def test_finish_and_placeholder_values_are_rejected_even_with_a_real_quote(
    value,
) -> None:
    # The quote is real (the story), the value is not an answer.
    out = summarize(intake_asking_budget(), budget=(value, ["مش راضي يديني"]))
    assert out["fields"]["budget"]["status"] == "not_provided"
    assert "invalid_value:budget" in out["case_summary"]["overrides"]


def test_a_real_budget_still_goes_through() -> None:
    intake = intake_asking_budget()
    intake["turns"].insert(
        3, {"role": "client", "content": "في حدود ٣٠٠٠ جنيه", "field": None, "at": "t"}
    )
    out = summarize(intake, budget=("3000 جنيه", ["في حدود ٣٠٠٠ جنيه"]))
    assert out["fields"]["budget"] == {"status": "provided", "value": "3000 جنيه"}


# --- "nothing more to add" is not evidence ---------------------------------------


@pytest.mark.parametrize("finish", [CLIENT_FINISH_TEXT, "خلاص", "بس كده", "ده كل حاجة"])
def test_finish_messages_are_not_client_evidence(finish) -> None:
    intake = intake_asking_budget()
    intake["turns"][-1]["content"] = finish
    assert client_messages(intake, ["سؤالي عن الفصل"]) == ["سؤالي عن الفصل", STORY]


def test_a_longer_answer_that_mentions_finishing_still_counts() -> None:
    intake = intake_asking_budget()
    intake["turns"][-1]["content"] = "ميزانيتي ٥٠٠٠ وبس كده"
    assert "ميزانيتي ٥٠٠٠ وبس كده" in client_messages(intake, [])


# --- the turn itself (already correct; pinned so it stays so) --------------------


@pytest.mark.anyio
async def test_finish_turn_saves_nothing_and_ends_intake() -> None:
    intake = intake_asking_budget()
    intake["turns"].pop()  # the button is pressed now
    intake["asked"] = {"facts": 1, "budget": 1}
    intake["agent_questions"] = 2
    # A model answer that would store the text, if the model were called.
    provider = MockLLMProvider(
        response_sequence=[
            json.dumps(
                {"fields": {"budget": CLIENT_FINISH_TEXT}, "declined": []},
                ensure_ascii=False,
            )
        ]
    )
    out = await run_turn(provider, intake, CLIENT_FINISH_TEXT)
    assert out.complete
    assert out.exit_reason == "client_finished"
    assert out.state["fields"]["budget"]["value"] is None
    assert not out.model_ok  # the model is not asked about a finish message
