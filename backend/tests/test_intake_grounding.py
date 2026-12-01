"""Intake values must come from the client's words (SCRUM-453, manual test 1 Dec).

Replays the conversation where the model filled the form with a city copied
from the prompt's example, a budget in Chinese and "لا يوجد" for fields never
asked, turned "اخدت اجازة اسبوع" into a date, and ignored «مستعجل».
"""

import json

import pytest
from services.intake.agent import new_intake_state, run_turn
from services.intake.fields import IntakeField
from services.intake.grounding import grounded, has_foreign_script, is_placeholder
from services.intake.prompts import build_system_prompt
from services.llm.providers.mock import MockLLMProvider

F = IntakeField
STORY = (
    "كان عندي رصيد ٣٠ ايام من اجازاتي، رحت واخد اجازة اسبوع "
    "راح المدير خصمهم من مرتبي !!"
)
# What the model returned for that message (audit event of 13:51, 1 Dec).
HALLUCINATED = {
    "facts": "خصم المدير أيام إجازتي من مرتبي رغم أن عندي رصيد ٣٠ يوماً",
    "parties": "المدير",
    "key_dates": "من أسبوع",
    "city": "طنطا",
    "budget": "不高",
    "documents": "لا يوجد",
    "deadlines": "لا يوجد",
    "preferred_times": "لا يوجد",
    "urgency": "soon",
}


def model(**fields) -> MockLLMProvider:
    return MockLLMProvider(
        response_sequence=[
            json.dumps({"fields": fields, "declined": []}, ensure_ascii=False)
        ]
    )


def asked(field: IntakeField, **provided) -> dict:
    state = new_intake_state()
    for key, value in provided.items():
        state["fields"][key] = {"status": "provided", "value": value}
    state["turns"].append({"role": "agent", "content": "؟", "field": field.value})
    state["asked"] = {field.value: 1}
    state["agent_questions"] = 1
    return state


def field_of(state, f: IntakeField) -> dict:
    return state["fields"][f.value]


# --- the check itself ------------------------------------------------------------


class TestGrounded:
    @pytest.mark.parametrize(
        ("field", "value"),
        [
            (F.CITY, "طنطا"),  # copied from the prompt's example
            (F.BUDGET, "不高"),
            (F.DOCUMENTS, "لا يوجد"),
            (F.PREFERRED_TIMES, "غير معروف"),
            (F.KEY_DATES, "من أسبوع"),  # "اجازة اسبوع" is a duration
            (F.KEY_DATES, "منذ أسبوع"),
            (F.KEY_DATES, "أسبوع"),
            (F.PARTIES, "صاحب العمل"),
            (F.BUDGET, "10000 جنيه"),
        ],
    )
    def test_not_in_the_story(self, field, value) -> None:
        assert not grounded(field, value, [STORY])

    @pytest.mark.parametrize(
        ("field", "value", "said"),
        [
            (F.KEY_DATES, "منذ ٣ أيام", "من ٣ ايام مش فاكر التاريخ"),
            (F.KEY_DATES, "أمس", "امبارح"),
            (F.KEY_DATES, "منذ أسبوعين", "رفدني من اسبوعين"),
            (F.KEY_DATES, "15 مارس", "يوم 15 مارس"),
            (F.KEY_DATES, "الشهر الماضي", "الشهر اللي فات"),
            (F.CITY, "طنطا", "أنا في طنطا"),
            (F.CITY, "الإسكندرية", "اسكندريه"),
            (F.BUDGET, "5000 جنيه", "في حدود ٥٠٠٠"),
            (F.PARTIES, "المدير", STORY),
            (F.FACTS, "فصل تعسفي", "اتفصلت"),
        ],
    )
    def test_in_the_clients_words(self, field, value, said) -> None:
        assert grounded(field, value, [said])

    def test_helpers(self) -> None:
        assert has_foreign_script("不高") and not has_foreign_script("Vodafone مصر")
        assert is_placeholder("لا يوجد.") and not is_placeholder("لا يوجد عقد مكتوب")
        assert not grounded(F.FACTS, "فصل", ["..."])


# --- the replayed conversation ---------------------------------------------------


@pytest.mark.anyio
class TestReplay:
    async def test_story_keeps_only_what_the_client_said(self) -> None:
        out = await run_turn(model(**HALLUCINATED), asked(F.FACTS), STORY)
        state = out.state
        assert field_of(state, F.FACTS)["status"] == "provided"
        assert field_of(state, F.PARTIES)["value"] == "المدير"
        for f in (
            F.KEY_DATES,
            F.CITY,
            F.BUDGET,
            F.DOCUMENTS,
            F.DEADLINES,
            F.PREFERRED_TIMES,
            F.URGENCY,  # a duration in the story is not urgency
        ):
            assert field_of(state, f)["status"] == "missing", f
            assert f"dropped_invalid:ungrounded:{f.value}" in out.overrides
        # So the date question is asked instead of being skipped.
        assert out.target_field == F.KEY_DATES.value

    @pytest.mark.parametrize(
        ("reply", "expected"),
        [
            ("مستعجل", "urgent"),
            ("مستعجل جدا", "urgent"),
            ("ايوة", "urgent"),
            ("مش مستعجل", "normal"),
            ("لا", "normal"),
            ("خلال أسابيع", "soon"),
        ],
    )
    async def test_urgency_reply_is_read_even_if_the_model_skips_it(
        self, reply, expected
    ) -> None:
        out = await run_turn(model(), asked(F.URGENCY, facts="x"), reply)
        assert field_of(out.state, F.URGENCY) == {
            "status": "provided",
            "value": expected,
        }
        assert out.target_field != F.URGENCY.value

    async def test_model_repeating_the_form_changes_nothing(self) -> None:
        state = asked(F.CITY, facts="فصلني المدير", parties="المدير")
        out = await run_turn(
            model(facts="فصلني المدير", parties="المدير", city="طنطا"),
            state,
            "طنطا",
        )
        assert out.changed_fields == ["city"]

    async def test_a_question_back_is_not_stored_as_the_answer(self) -> None:
        out = await run_turn(model(), asked(F.CITY, facts="x"), "يعني إيه؟")
        assert field_of(out.state, F.CITY)["status"] == "missing"

    async def test_opening_turn_checks_against_the_chat(self) -> None:
        state = new_intake_state()
        out = await run_turn(
            model(facts="خصم من المرتب", city="طنطا", parties="المدير"),
            state,
            None,
            opening_context=["المدير خصم من مرتبي"],
        )
        assert field_of(out.state, F.CITY)["status"] == "missing"
        assert field_of(out.state, F.PARTIES)["value"] == "المدير"


def test_prompt_example_has_no_city_to_copy_and_teaches_durations() -> None:
    prompt = build_system_prompt()
    assert "طنطا" not in prompt
    assert "اخدت اجازة اسبوع" in prompt
    assert 'Never write "لا يوجد"' in prompt


# --- right words, wrong field (second manual test, 1 Dec) ---------------------

LONG_MESSAGE = (
    "فصلني صاحب العمل (شركة النور للتجارة) دون إنذار بعد أربع سنوات في القاهرة "
    "يوم 15 نوفمبر ولم أستلم مستحقاتي. أريد تعويض الفصل التعسفي ومستحقات نهاية "
    "الخدمة. معي عقد العمل وخطاب إنهاء الخدمة، والميزانية 500 جنيه والأمر عاجل "
    "خلال أيام."
)
# What the model returned for it (workflow state of that intake).
MISPLACED = {
    "facts": "فصلني صاحب العمل (شركة النور للتجارة) دون إنذار بعد أربع سنوات",
    "parties": "صاحب العمل (شركة النور للتجارة)",
    "key_dates": "15 نوفمبر",
    "city": "القاهرة",
    "budget": "500 جنيه",
    "documents": "عقد العمل, خطاب إنهاء الخدمة, الميزانية 500 جنيه",
    "preferred_times": "عاجل خلال أيام",
}


@pytest.mark.anyio
async def test_each_piece_lands_in_its_own_field() -> None:
    out = await run_turn(model(**MISPLACED), asked(F.KEY_DATES), LONG_MESSAGE)
    fields = out.state["fields"]
    assert fields["documents"]["value"] == "عقد العمل، خطاب إنهاء الخدمة"
    assert fields["budget"]["value"] == "500 جنيه"
    assert fields["preferred_times"]["status"] == "missing"
    assert fields["urgency"] == {"status": "provided", "value": "urgent"}
    assert "wrong_field:preferred_times" in " ".join(out.overrides)
    assert "urgency_from_words" in out.overrides


@pytest.mark.parametrize(
    ("field", "value", "kept"),
    [
        (F.DOCUMENTS, "عقد العمل وخطاب الفصل", "عقد العمل وخطاب الفصل"),
        (F.DOCUMENTS, "الميزانية 500 جنيه", None),
        (
            F.DOCUMENTS,
            "عقد العمل وورقة الفصل والميزانية 500 جنيه",
            "عقد العمل وورقة الفصل",
        ),
        (F.PREFERRED_TIMES, "عاجل خلال أيام", None),
        (F.PREFERRED_TIMES, "السبت الصبح، الموضوع عاجل", "السبت الصبح، الموضوع عاجل"),
        (F.PREFERRED_TIMES, "أي يوم بعد الساعة 5", "أي يوم بعد الساعة 5"),
        (F.CITY, "القاهرة", "القاهرة"),
    ],
)
def test_keep_in_field(field, value, kept) -> None:
    from services.intake.grounding import keep_in_field

    assert keep_in_field(field, value) == kept


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("الموضوع مش مستعجل خالص، فصلوني الشهر اللي فات", "normal"),
        ("اترفدت امبارح والموضوع مستعجل جدا", "urgent"),
    ],
)
async def test_stated_urgency_in_a_long_message(message, expected) -> None:
    out = await run_turn(model(), asked(F.FACTS), message)
    assert out.state["fields"]["urgency"]["value"] == expected


@pytest.mark.anyio
async def test_a_duration_in_the_story_is_not_urgency() -> None:
    out = await run_turn(model(), asked(F.FACTS), STORY)
    assert out.state["fields"]["urgency"]["status"] == "missing"


def test_prompt_says_which_field_each_piece_goes_to() -> None:
    prompt = build_system_prompt()
    assert 'never to "preferred_times"' in prompt and 'never to "documents"' in prompt
