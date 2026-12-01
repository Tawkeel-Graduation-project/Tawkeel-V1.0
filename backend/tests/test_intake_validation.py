"""Summary validation against the client's own words (SCRUM-339)."""

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from services.intake import service as intake_svc
from services.intake import summary as summary_svc
from services.intake.agent import new_intake_state
from services.intake.service import take_turn
from services.intake.summary import approve_summary, review_values, update_summary
from services.intake.validation import (
    VALIDATION_VERSION,
    validate_summary,
    validation_audit,
    with_validation,
)
from services.llm.providers.mock import MockLLMProvider
from sqlalchemy.orm import Session

CHAT = [
    {"role": "user", "content": "صاحب الشغل رفدني في يناير", "citations": []},
    {"role": "assistant", "content": "المادة 111 من قانون العمل لسنة 2003"},
]


def intake(fields: dict, *, evidence=None, overview=None, edited=()) -> dict:
    data = new_intake_state()
    for key, value in fields.items():
        data["fields"][key] = {"status": "provided", "value": value}
    data["case_summary"] = {
        "version": "intake-summary-v1",
        "source": "generated",
        "overview": overview,
        "evidence": evidence or {},
        "cited_articles": [],
        "client_edited": list(edited),
        "overrides": [],
    }
    return data


def flags(data: dict, said: list[str]) -> dict:
    return validate_summary(data, said)["flags"]


# --- numbers, dates and amounts ---------------------------------------------------


class TestNumbers:
    def test_invented_year_is_flagged(self) -> None:
        out = flags(intake({"key_dates": "يناير 2019"}), ["رفدني في يناير"])
        assert out == {"key_dates": [{"issue": "unsupported_number", "detail": "2019"}]}

    @pytest.mark.parametrize(
        "value,said",
        [
            ("3000 جنيه", "ميزانيتي ٣٠٠٠ جنيه"),  # Arabic-Indic digits
            ("3,000 جنيه", "حوالي 3000"),  # thousands separator
            ("15/1/2026", "يوم 15/1/2026"),
            ("05 يناير", "يوم 5 يناير"),  # leading zero
        ],
    )
    def test_numbers_the_client_wrote_pass(self, value, said) -> None:
        assert flags(intake({"key_dates": value}), [said]) == {}

    def test_assistant_numbers_are_not_the_clients_words(self) -> None:
        """'2003' only appears in the assistant's answer, so it is flagged."""
        data = with_validation(intake({"facts": "رفدني صاحب الشغل في 2003"}), CHAT)
        assert data["validation"]["flags"]["facts"] == [
            {"issue": "unsupported_number", "detail": "2003"}
        ]


# --- months ----------------------------------------------------------------------


class TestMonths:
    def test_invented_month_is_flagged_with_its_name(self) -> None:
        out = flags(intake({"key_dates": "مارس"}), ["رفدني في يناير"])
        assert out["key_dates"] == [{"issue": "unsupported_month", "detail": "مارس"}]

    def test_any_spelling_of_the_same_month_counts(self) -> None:
        assert flags(intake({"key_dates": "مارس"}), ["في آذار اللي فات"]) == {}

    def test_ambiguous_short_names_need_a_day_number(self) -> None:
        # "اب" is also "father": not a month unless it follows a day number.
        assert flags(intake({"parties": "الاب والابن"}), ["الاب والابن"]) == {}
        out = flags(intake({"key_dates": "15 آب"}), ["الخامس عشر"])
        assert out["key_dates"][0]["issue"] == "unsupported_number"
        assert {"issue": "unsupported_month", "detail": "أغسطس"} in out["key_dates"]


# --- source ----------------------------------------------------------------------


class TestSource:
    def test_value_with_no_quote_and_no_shared_words_is_flagged(self) -> None:
        out = flags(intake({"city": "الإسكندرية"}), ["رفدني صاحب الشغل"])
        assert out == {"city": [{"issue": "no_source", "detail": None}]}

    def test_a_shared_word_is_enough(self) -> None:
        assert flags(intake({"city": "مدينة طنطا"}), ["أنا من طنطا"]) == {}

    def test_spelling_variants_still_share_the_word(self) -> None:
        assert flags(intake({"city": "القاهره"}), ["ساكن في القاهرة"]) == {}

    def test_stopwords_do_not_count_as_a_source(self) -> None:
        out = flags(intake({"city": "في الإسكندرية"}), ["كان في الشغل"])
        assert out["city"] == [{"issue": "no_source", "detail": None}]

    def test_a_supporting_quote_is_a_source(self) -> None:
        data = intake({"parties": "المالك"}, evidence={"parties": ["صاحب البيت"]})
        assert flags(data, ["صاحب البيت عايز يطردني"]) == {}


# --- niche and urgency -----------------------------------------------------------


class TestClassification:
    def test_urgency_contradicting_the_clients_words(self) -> None:
        data = intake({"urgency": "urgent"}, evidence={"urgency": ["مش عاجل"]})
        assert flags(data, ["مش عاجل"]) == {
            "urgency": [{"issue": "mismatch", "detail": "normal"}]
        }

    def test_urgency_matching_the_clients_words(self) -> None:
        data = intake({"urgency": "urgent"}, evidence={"urgency": ["الجلسة بكرة"]})
        assert flags(data, ["الجلسة بكرة"]) == {}

    def test_niche_contradicting_a_label_the_client_chose(self) -> None:
        data = intake({"niche": "labor"}, evidence={"niche": ["عقارات وإيجارات"]})
        assert flags(data, ["عقارات وإيجارات"]) == {
            "niche": [{"issue": "mismatch", "detail": "real_estate"}]
        }

    def test_classifications_without_quotes_are_not_flagged(self) -> None:
        assert flags(intake({"niche": "labor", "urgency": "soon"}), ["رفدني"]) == {}


# --- what is and isn't checked ---------------------------------------------------


class TestScope:
    def test_client_edits_are_not_checked(self) -> None:
        data = intake({"key_dates": "مارس 2019"}, edited=["key_dates"])
        assert flags(data, ["رفدني"]) == {}

    def test_not_provided_fields_are_not_checked(self) -> None:
        data = new_intake_state()
        data["fields"]["city"] = {"status": "not_provided", "value": None}
        result = validate_summary(data, ["x"])
        assert result["checked"] == 0 and result["flags"] == {}

    def test_overview_numbers_and_months_are_checked(self) -> None:
        data = intake({}, overview="عامل فُصل في مارس 2019.")
        assert flags(data, ["رفدني في يناير"]) == {
            "overview": [
                {"issue": "unsupported_number", "detail": "2019"},
                {"issue": "unsupported_month", "detail": "مارس"},
            ]
        }

    def test_edited_overview_is_not_checked(self) -> None:
        data = intake({}, overview="في مارس 2019", edited=["overview"])
        assert flags(data, ["x"]) == {}

    def test_record_and_audit_counts_without_client_text(self) -> None:
        data = intake({"city": "الإسكندرية", "key_dates": "2019"}, overview="منذ 2019")
        result = validate_summary(data, ["رفدني"])
        assert result["version"] == VALIDATION_VERSION
        assert result["checked"] == 3
        audit = validation_audit(result)
        assert audit["flagged_fields"] == ["city", "key_dates", "overview"]
        assert audit["issues"] == {"no_source": 1, "unsupported_number": 2}
        assert "الإسكندرية" not in json.dumps(audit, ensure_ascii=False)


# --- workflow --------------------------------------------------------------------


def run(data, *, phase="INTAKE", status="running"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        kind="intake",
        status=status,
        case_id=None,
        conversation_id=uuid.uuid4(),
        state={"phase": phase, "context": {"messages": CHAT}, "intake": data},
        created_at=datetime.now(UTC),
    )


@pytest.mark.anyio
async def test_final_turn_validates_the_generated_summary() -> None:
    data = new_intake_state()
    for key in data["fields"]:
        if key != "preferred_times":
            data["fields"][key] = {"status": "provided", "value": "x"}
    data["fields"]["facts"] = {"status": "provided", "value": "رفدني"}
    data["turns"] = [
        {"role": "agent", "content": "؟", "field": "preferred_times", "at": "t"}
    ]
    data["asked"] = {"preferred_times": 1}
    turn = json.dumps(
        {"fields": {"preferred_times": "بعد العصر"}, "action": "finish"},
        ensure_ascii=False,
    )
    summary = json.dumps(
        {
            "overview": "عامل فُصل في مارس 2019.",
            "facts": {"value": "رفده صاحب الشغل", "evidence": ["صاحب الشغل رفدني"]},
        },
        ensure_ascii=False,
    )
    r = run(data)
    with (
        patch.object(intake_svc, "get_run", return_value=r),
        patch.object(intake_svc, "log_event") as log_event,
        patch("services.workflows.service.log_event"),
    ):
        saved, _ = await take_turn(
            Mock(spec=Session),
            MockLLMProvider(response_sequence=[turn, summary]),
            r.id,
            actor_id=uuid.uuid4(),
            client_message="بعد العصر",
        )
    validation = saved.state["intake"]["validation"]
    assert set(validation["flags"]["overview"][0].values()) == {
        "unsupported_number",
        "2019",
    }
    audit = log_event.call_args.kwargs["after"]["summary"]["validation"]
    assert "overview" in audit["flagged_fields"]


def reviewed() -> SimpleNamespace:
    data = intake(
        {
            "facts": "رفدني صاحب الشغل",
            "niche": "labor",
            "parties": "صاحب الشغل",
            "key_dates": "مارس 2019",
            "urgency": "soon",
            "city": "الإسكندرية",
            "budget": "x",
        },
        overview="عامل فُصل.",
    )
    data["complete"] = True
    data = with_validation(data, CHAT)
    return run(data, phase="SUMMARY_REVIEW", status="awaiting_approval")


class TestReview:
    def test_editing_a_flagged_field_clears_its_flags(self) -> None:
        r = reviewed()
        assert {"key_dates", "city"} <= set(r.state["intake"]["validation"]["flags"])
        with (
            patch.object(summary_svc, "get_run", return_value=r),
            patch.object(summary_svc, "log_event"),
        ):
            update_summary(
                Mock(spec=Session),
                r.id,
                {"key_dates": "يناير 2025"},
                actor_id=uuid.uuid4(),
            )
        remaining = r.state["intake"]["validation"]["flags"]
        assert "key_dates" not in remaining
        assert "city" in remaining  # untouched fields are re-checked, not cleared

    def test_flags_do_not_block_approval_or_reach_the_lawyer(self) -> None:
        r = reviewed()
        assert r.state["intake"]["validation"]["flags"]
        with (
            patch.object(summary_svc, "get_run", return_value=r),
            patch.object(summary_svc, "log_event"),
            patch("services.workflows.service.log_event"),
        ):
            approve_summary(
                Mock(spec=Session),
                r.id,
                review_values(r.state["intake"]),
                actor_id=uuid.uuid4(),
            )
        snapshot = json.dumps(r.state["summary"], ensure_ascii=False)
        assert r.state["phase"] == "APPROVED"
        assert "validation" not in r.state["summary"]
        assert "unsupported" not in snapshot and "no_source" not in snapshot

    def test_api_response_lists_flags_for_the_client(self) -> None:
        from app.client.schemas import IntakeResponse

        data = IntakeResponse.from_workflow(reviewed()).model_dump()
        assert data["summary_flags"]["city"] == [{"issue": "no_source", "detail": None}]
        assert {"issue": "unsupported_number", "detail": "2019"} in data[
            "summary_flags"
        ]["key_dates"]
        running = IntakeResponse.from_workflow(run(new_intake_state())).model_dump()
        assert running["summary_flags"] == {}
