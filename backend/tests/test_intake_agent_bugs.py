"""Regression tests for intake-agent bugs found on a real model (SCRUM-453..457).

Each test replays a turn from the manual test on qwen2.5:7b, with the model
scripted to make the same mistake, and pins down what the code does now.
"""

import json

import pytest
from services.intake.agent import (
    is_real_decline,
    new_intake_state,
    niche_from_keywords,
    run_turn,
)
from services.intake.fields import IntakeField
from services.intake.niches import Niche
from services.intake.prompts import (
    MAX_PROMPT_TURNS,
    build_messages,
    build_system_prompt,
)
from services.llm.providers.mock import MockLLMProvider

F = IntakeField
STORY = (
    "انا دكتور تخدير واهل المريضة بيتهموني بالاهمال الطبي في نوع التخدير لان "
    "المريضة جالها حساسية منه وفي غيبوبة دلوقتي بس هما مبلغوش ان عندها حساسية"
)


def prop(action="ask", target=None, question=None, declined=None, **fields) -> str:
    return json.dumps(
        {
            "fields": fields,
            "declined": declined or [],
            "action": action,
            "target_field": target,
            "question": question,
        },
        ensure_ascii=False,
    )


def asked(field: IntakeField, *, times: int = 1, **provided) -> dict:
    """State where ``field`` was just asked and ``provided`` are known."""
    state = new_intake_state()
    for key, value in provided.items():
        state["fields"][key] = {"status": "provided", "value": value}
    state["turns"].append({"role": "agent", "content": "؟", "field": field.value})
    state["asked"] = {field.value: times}
    state["agent_questions"] = times
    return state


def status(state, f: IntakeField) -> str:
    return state["fields"][f.value]["status"]


@pytest.mark.anyio
class TestFactsNotWiped:
    """SCRUM-453: a wrong decline from the model must not erase an answer."""

    async def test_model_decline_without_dont_know_is_ignored(self) -> None:
        model = MockLLMProvider(
            response_sequence=[
                prop(target="key_dates", question="متى؟", declined=["facts"])
            ]
        )
        out = await run_turn(model, asked(F.FACTS), STORY)
        assert status(out.state, F.FACTS) != "not_provided"
        assert "dropped_invalid:decline:facts" in out.overrides

    async def test_real_dont_know_is_still_accepted(self) -> None:
        model = MockLLMProvider(
            response_sequence=[
                prop(target="city", question="فين؟", declined=["budget"])
            ]
        )
        out = await run_turn(model, asked(F.BUDGET, facts="x"), "مش عارف الميزانية")
        assert status(out.state, F.BUDGET) == "not_provided"


@pytest.mark.anyio
class TestRelativeDates:
    """SCRUM-454: "من ٣ ايام" is a date, even with "مش فاكر التاريخ"."""

    @pytest.mark.parametrize(
        "text", ["من ٣ ايام مش فاكر التاريخ", "من 3 ايام مش فاكر", "مش فاكر من ٢ اسبوع"]
    )
    def test_a_number_means_it_is_an_answer(self, text) -> None:
        assert not is_real_decline(text)

    async def test_decline_of_a_relative_date_is_refused(self) -> None:
        model = MockLLMProvider(
            response_sequence=[
                prop(target="parties", question="مين؟", declined=["key_dates"])
            ]
        )
        out = await run_turn(
            model, asked(F.KEY_DATES, facts="x"), "من ٣ ايام مش فاكر التاريخ"
        )
        assert status(out.state, F.KEY_DATES) != "not_provided"

    def test_prompt_teaches_relative_dates(self) -> None:
        prompt = build_system_prompt()
        assert "Relative times are complete answers" in prompt
        assert "من ٣ ايام" in prompt and "امبارح" in prompt
        assert "مش فاكر التاريخ بالظبط" in prompt


class TestNicheKeywords:
    """SCRUM-455: classify clear cases without asking the client."""

    @pytest.mark.parametrize(
        "text,expected",
        [
            (STORY, Niche.CRIMINAL),
            ("صاحب الشغل رفدني ومدانيش مرتبي", Niche.LABOR),
            ("مراتي عايزة الطلاق وحضانة العيال", Niche.PERSONAL_STATUS),
            ("صاحب البيت عايز يطردني من الشقة", Niche.REAL_ESTATE),
            ("واحد كتبلي شيك من غير رصيد", Niche.ECONOMIC),
            ("عندي مشكلة ومش عارف أعمل ايه", None),
        ],
    )
    def test_keywords(self, text, expected) -> None:
        assert niche_from_keywords([text]) == expected


class TestNicheKeywordsLeadingWaw:
    """SCRUM-690: a leading «و» and a mention of «شركة» must not hide labour."""

    @pytest.mark.parametrize(
        "text",
        [
            "شغال في شركة ورفدوني",
            "شغال في شركة وفصلوني",
            "شغال في شركة ومرتبي متأخر",
        ],
    )
    def test_employee_at_a_company_is_labour(self, text) -> None:
        assert niche_from_keywords([text]) == Niche.LABOR

    @pytest.mark.parametrize(
        "text",
        ["شريكي في الشركة", "فاتورة", "توريد", "بعتله البضاعة وفاتورة"],
    )
    def test_real_commercial_cases_stay_commercial(self, text) -> None:
        assert niche_from_keywords([text]) == Niche.COMMERCIAL

    def test_company_alone_still_hints_commercial(self) -> None:
        assert niche_from_keywords(["عندي مشكلة مع شركة"]) == Niche.COMMERCIAL

    def test_waw_in_the_root_still_matches(self) -> None:
        assert niche_from_keywords(["ابويا مات وعايزين نقسم ورث"]) == (
            Niche.PERSONAL_STATUS
        )


@pytest.mark.anyio
class TestNicheFallback:
    async def test_model_gives_no_niche_but_the_story_is_clear(self) -> None:
        model = MockLLMProvider(
            response_sequence=[prop(target="key_dates", question="متى؟", facts=STORY)]
        )
        out = await run_turn(model, asked(F.FACTS), STORY)
        assert out.state["fields"]["niche"] == {
            "status": "provided",
            "value": "criminal",
        }
        assert "niche_from_keywords" in out.overrides
        assert out.target_field != "niche"  # the long list question is skipped

    async def test_model_niche_wins_over_keywords(self) -> None:
        model = MockLLMProvider(
            response_sequence=[
                prop(target="key_dates", question="متى؟", facts=STORY, niche="civil")
            ]
        )
        out = await run_turn(model, asked(F.FACTS), STORY)
        assert out.state["fields"]["niche"]["value"] == "civil"
        assert "niche_from_keywords" not in out.overrides

    async def test_client_who_said_dont_know_is_not_overridden(self) -> None:
        state = asked(F.NICHE, facts="x")
        state["fields"]["niche"] = {"status": "not_provided", "value": None}
        model = MockLLMProvider(
            response_sequence=[prop(target="city", question="فين؟")]
        )
        out = await run_turn(model, state, "صاحب الشغل رفدني")
        assert status(out.state, F.NICHE) == "not_provided"


@pytest.mark.anyio
class TestShortDontKnow:
    """SCRUM-456: «مش عارف» to the question just asked is final at once."""

    @pytest.mark.parametrize("reply", ["مش عارف", "غير متأكد", "مش متأكد.", "تخطي"])
    async def test_not_asked_again(self, reply) -> None:
        # The model returns a valid reply but misses the decline.
        model = MockLLMProvider(
            response_sequence=[prop(target="niche", question="أي نوع؟")]
        )
        out = await run_turn(model, asked(F.NICHE, facts="x"), reply)
        assert status(out.state, F.NICHE) == "not_provided"
        assert "decline_by_code:niche" in out.overrides
        assert out.target_field != "niche"

    async def test_no_documents_is_an_answer(self) -> None:
        state = asked(
            F.DOCUMENTS,
            **{
                f.value: "x"
                for f in F
                if f.value not in ("documents", "deadlines", "preferred_times")
            },
        )
        state["fields"]["niche"] = {"status": "provided", "value": "labor"}
        state["fields"]["urgency"] = {"status": "provided", "value": "soon"}
        model = MockLLMProvider(
            response_sequence=[prop(target="deadlines", question="جلسات؟")]
        )
        out = await run_turn(model, state, "لا يوجد")
        assert out.state["fields"]["documents"] == {
            "status": "provided",
            "value": "لا يوجد",
        }

    async def test_long_reply_with_dont_know_is_left_to_the_model(self) -> None:
        reply = "مش عارف بالظبط بس هو حصل في القاهرة لما كنت راجع من الشغل بالليل"
        model = MockLLMProvider(
            response_sequence=[prop(target="key_dates", question="متى؟")]
        )
        out = await run_turn(model, asked(F.KEY_DATES, facts="x"), reply)
        assert status(out.state, F.KEY_DATES) == "missing"


class TestPromptExtractsEveryField:
    """SCRUM-457: one message often answers several fields."""

    def test_prompt_asks_for_all_fields_in_the_message(self) -> None:
        prompt = build_system_prompt()
        assert "not only the field the app asked about" in prompt
        assert "names the parties" in prompt
        # The model reads; it never writes questions or picks what to ask.
        assert "you do NOT write questions" in prompt
        assert '"question"' not in prompt and '"target_field"' not in prompt
        # The worked example fills several fields from one message.
        example = prompt[prompt.index("Example (") : prompt.index("Niche list")]
        for key in ("facts", "parties", "key_dates", "niche"):
            assert f'"{key}"' in example

    def test_history_is_short(self) -> None:
        assert MAX_PROMPT_TURNS == 6
        state = new_intake_state()
        turns = [{"role": "client", "content": f"رسالة {i}"} for i in range(20)]
        user = build_messages(state["fields"], turns, "x", last_target=None)[1].content
        assert "رسالة 19" in user and "رسالة 13" not in user


def test_questions_use_everyday_words_not_legal_jargon() -> None:
    """A normal client must understand every question the code asks."""
    from services.intake.agent import FACTS_BEFORE_FINISH_TEXT, OPENING_TEXT
    from services.intake.fields import TEMPLATE_QUESTIONS

    jargon = ("الناحية القانونية", "الأطراف", "الوقائع", "التكييف", "نوع القضية")
    for text in [OPENING_TEXT, FACTS_BEFORE_FINISH_TEXT, *TEMPLATE_QUESTIONS.values()]:
        for word in jargon:
            assert word not in text, (word, text)
    assert F.NICHE not in TEMPLATE_QUESTIONS


# --- city the client named, missed by the model (2 Dec manual test) ----------

LONG_MESSAGE = (
    "فصلني صاحب العمل (شركة النور للتجارة) دون إنذار بعد أربع سنوات في القاهرة "
    "يوم 15 نوفمبر ولم أستلم مستحقاتي. معي عقد العمل وخطاب إنهاء الخدمة، "
    "والميزانية 500 جنيه للاستشارة والأمر عاجل خلال أيام."
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (LONG_MESSAGE, "القاهرة"),
        ("ساكن بالجيزة وشغال في القاهرة", "الجيزة"),  # the first one named
        ("في اسكندرية", "الإسكندرية"),
        ("الشركة في 6 أكتوبر", "6 أكتوبر"),
        ("والمصنع في المنصورة", "المنصورة"),
        ("بني سويف", "بني سويف"),
        ("اتفصلت في أكتوبر", None),  # a month, not the city
        ("شغال في هيئة قناة السويس", None),  # the canal, not the city
        ("المنيل", None),
        ("مش عارف", None),
    ],
)
def test_city_from_words(text, expected) -> None:
    from services.intake.places import city_from_words

    assert city_from_words([text]) == expected


@pytest.mark.anyio
class TestCityFallback:
    async def test_model_skips_the_city_the_client_named(self) -> None:
        # The recorded run: six fields filled, no city, then the city question.
        model = MockLLMProvider(
            response_sequence=[
                prop(
                    facts="فصلني صاحب العمل دون إنذار في القاهرة يوم 15 نوفمبر",
                    parties="صاحب العمل (شركة النور للتجارة)",
                    key_dates="15 نوفمبر",
                    budget="500 جنيه",
                )
            ]
        )
        state = asked(F.KEY_DATES, facts="x", niche="labor")
        out = await run_turn(model, state, LONG_MESSAGE)
        assert out.state["fields"]["city"] == {
            "status": "provided",
            "value": "القاهرة",
        }
        assert "city_from_words" in out.overrides
        assert out.target_field != "city"

    async def test_model_city_wins(self) -> None:
        model = MockLLMProvider(response_sequence=[prop(city="مدينة نصر")])
        state = asked(F.CITY, facts="x", niche="labor")
        out = await run_turn(model, state, "مدينة نصر في القاهرة")
        assert out.state["fields"]["city"]["value"] == "مدينة نصر"
        assert "city_from_words" not in out.overrides

    async def test_city_said_earlier_is_kept_when_the_client_finishes(self) -> None:
        state = asked(F.CITY, facts="x", niche="labor")
        state["turns"].insert(
            0, {"role": "client", "content": LONG_MESSAGE, "field": None}
        )
        out = await run_turn(MockLLMProvider(), state, "ليس لدي ما أضيفه.")
        assert out.state["fields"]["city"]["value"] == "القاهرة"

    async def test_declined_city_is_not_overridden(self) -> None:
        state = asked(F.BUDGET, facts="x", niche="labor")
        state["fields"]["city"] = {"status": "not_provided", "value": None}
        model = MockLLMProvider(response_sequence=[prop()])
        out = await run_turn(model, state, "في القاهرة بس مش عارف الميزانية")
        assert status(out.state, F.CITY) == "not_provided"
