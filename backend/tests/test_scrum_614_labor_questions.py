"""SCRUM-614: labour versions of the intake questions, used only for labour cases."""

from __future__ import annotations

import pytest
from services.intake.agent import ASKED_FIELDS, new_intake_state, run_turn
from services.intake.fields import (
    LABOR_TEMPLATE_QUESTIONS,
    TEMPLATE_QUESTIONS,
    IntakeField,
    question_for,
)
from services.intake.niches import Niche
from services.llm.providers.mock import MockLLMProvider

F = IntakeField
GARBAGE = "not json at all"


def state_with(**values) -> dict:
    state = new_intake_state()
    for key, v in values.items():
        state["fields"][key] = {"status": "provided", "value": v}
    return state


# --- question_for -------------------------------------------------------------


@pytest.mark.parametrize("field", list(LABOR_TEMPLATE_QUESTIONS))
def test_labour_case_gets_the_labour_question(field: IntakeField) -> None:
    assert question_for(field, "labor") == LABOR_TEMPLATE_QUESTIONS[field]
    assert question_for(field, "labor") != TEMPLATE_QUESTIONS[field]


@pytest.mark.parametrize("niche", [n.value for n in Niche if n is not Niche.LABOR])
@pytest.mark.parametrize("field", ASKED_FIELDS)
def test_other_case_types_keep_the_generic_question(niche: str, field) -> None:
    assert question_for(field, niche) == TEMPLATE_QUESTIONS[field]


@pytest.mark.parametrize("niche", [None, "", "not-a-niche"])
def test_unknown_case_type_keeps_the_generic_question(niche) -> None:
    for field in ASKED_FIELDS:
        assert question_for(field, niche) == TEMPLATE_QUESTIONS[field]


def test_facts_budget_and_times_have_no_labour_version() -> None:
    """Asked the same for everyone; facts is asked before the case type is known."""
    for field in (F.FACTS, F.BUDGET, F.PREFERRED_TIMES):
        assert question_for(field, "labor") == TEMPLATE_QUESTIONS[field]
    assert set(LABOR_TEMPLATE_QUESTIONS) <= set(ASKED_FIELDS)
    assert F.NICHE not in LABOR_TEMPLATE_QUESTIONS


# --- wording ------------------------------------------------------------------


def test_labour_questions_use_everyday_words() -> None:
    jargon = ("الناحية القانونية", "الأطراف", "الوقائع", "التكييف", "نوع القضية")
    for text in LABOR_TEMPLATE_QUESTIONS.values():
        for word in jargon:
            assert word not in text, (word, text)


def test_labour_questions_ask_what_a_labour_lawyer_needs() -> None:
    q = LABOR_TEMPLATE_QUESTIONS
    # Employer kind decides whether the labour law applies at all.
    assert all(w in q[F.PARTIES] for w in ("شركة خاصة", "حكومة", "بيت", "مرتبك"))
    # Start of the job and the last working day.
    assert "من إمتى" in q[F.KEY_DATES] and "آخر يوم شغل" in q[F.KEY_DATES]
    assert all(w in q[F.DOCUMENTS] for w in ("العقد", "التأمينات", "استقالة"))
    assert "مكتب العمل" in q[F.DEADLINES]


def test_labour_questions_keep_the_answer_hints_the_parser_relies_on() -> None:
    """«مفيش» is a valid answer for documents/deadlines, and the urgency
    question still offers the same three choices as the generic one."""
    for f in (F.DOCUMENTS, F.DEADLINES):
        assert "«مفيش»" in LABOR_TEMPLATE_QUESTIONS[f]
    urgency = LABOR_TEMPLATE_QUESTIONS[F.URGENCY]
    for choice in ("مستعجل؟", "خلال أيام", "خلال أسابيع", "مش مستعجل"):
        assert choice in urgency


# --- the agent asks them ------------------------------------------------------

LABOUR_START = {"facts": "اترفدت من الشغل", "niche": "labor"}


@pytest.mark.anyio
async def test_agent_asks_labour_question_once_the_case_is_labour() -> None:
    out = await run_turn(
        MockLLMProvider(response_sequence=[GARBAGE, GARBAGE]),
        state_with(**LABOUR_START),
        "اترفدت",
    )
    assert out.target_field == "parties"
    assert out.agent_message == LABOR_TEMPLATE_QUESTIONS[F.PARTIES]


@pytest.mark.anyio
async def test_agent_keeps_generic_question_for_other_cases() -> None:
    out = await run_turn(
        MockLLMProvider(response_sequence=[GARBAGE, GARBAGE]),
        state_with(facts="خلاف على الإيجار", niche="real_estate"),
        "خلاف على الإيجار",
    )
    assert out.target_field == "parties"
    assert out.agent_message == TEMPLATE_QUESTIONS[F.PARTIES]


@pytest.mark.anyio
async def test_agent_keeps_generic_question_while_case_type_unknown() -> None:
    out = await run_turn(
        MockLLMProvider(response_sequence=[GARBAGE, GARBAGE]),
        state_with(facts="عندي مشكلة"),
        "عندي مشكلة",
    )
    assert out.target_field == "parties"
    assert out.agent_message == TEMPLATE_QUESTIONS[F.PARTIES]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("answer", "expected"),
    [("ايوه", "urgent"), ("لا", "normal"), ("خلال أسابيع", "soon")],
)
async def test_short_answers_to_the_labour_urgency_question_still_parse(
    answer: str, expected: str
) -> None:
    before = state_with(
        **LABOUR_START, parties="شركة خاصة", key_dates="من سنتين لحد امبارح"
    )
    asked = await run_turn(
        MockLLMProvider(response_sequence=[GARBAGE, GARBAGE]), before, "تمام"
    )
    assert asked.target_field == "urgency"
    assert asked.agent_message == LABOR_TEMPLATE_QUESTIONS[F.URGENCY]

    out = await run_turn(
        MockLLMProvider(response_sequence=[GARBAGE, GARBAGE]), asked.state, answer
    )
    assert out.state["fields"]["urgency"] == {"status": "provided", "value": expected}


@pytest.mark.anyio
async def test_none_answer_to_labour_documents_question_is_an_answer() -> None:
    before = state_with(
        **LABOUR_START,
        parties="شركة خاصة",
        key_dates="من سنتين",
        urgency="soon",
        city="القاهرة",
        budget="مش عارف",
    )
    asked = await run_turn(
        MockLLMProvider(response_sequence=[GARBAGE, GARBAGE]), before, "تمام"
    )
    assert asked.agent_message == LABOR_TEMPLATE_QUESTIONS[F.DOCUMENTS]
    out = await run_turn(
        MockLLMProvider(response_sequence=[GARBAGE, GARBAGE]), asked.state, "مفيش"
    )
    assert out.state["fields"]["documents"]["status"] in {"provided", "not_provided"}
    assert out.target_field != "documents"
