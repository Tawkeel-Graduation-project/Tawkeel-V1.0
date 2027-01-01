"""Documents must be ones the client mentioned (SCRUM-605, SCRUM-442 walkthrough).

The approved summary listed «وثيقة إجازة العمل السنوية», which the client
never mentioned, and the lawyer saw it. The client's story said «اجازة», and
the old check needed only one shared word, so the invented document passed
both the turn-by-turn check and the final summary. Each document is now
checked on its own: words naming the kind of paper («وثيقة», «صورة»...) may
be added by the model, every other real word must be the client's.
"""

import json

import pytest
from services.intake.agent import new_intake_state, run_turn
from services.intake.case_summary import SummaryProposal, apply_proposal
from services.intake.fields import IntakeField
from services.intake.grounding import document_grounded, ground_documents, grounded
from services.llm.providers.mock import MockLLMProvider

F = IntakeField
STORY = (
    "كان عندي رصيد ٣٠ ايام من اجازاتي، رحت واخد اجازة اسبوع "
    "راح المدير خصمهم من مرتبي !!"
)
INVENTED = "وثيقة إجازة العمل السنوية"
DOCS_ANSWER = "معايا عقد العمل وكشف المرتب"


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


# --- the check itself ------------------------------------------------------------


class TestDocumentGrounded:
    def test_the_reported_document_is_not_in_the_story(self) -> None:
        # «اجازة» is the client's word, «السنوية» is not.
        assert not document_grounded(INVENTED, STORY)
        assert not grounded(F.DOCUMENTS, INVENTED, [STORY])

    @pytest.mark.parametrize(
        ("document", "said"),
        [
            ("عقد العمل", DOCS_ANSWER),
            ("كشف المرتب", DOCS_ANSWER),
            # Words naming the kind of paper may be added by the model.
            ("صورة البطاقة", "معايا البطاقة"),
            ("نسخة من عقد العمل", "عندي عقد العمل"),
            ("خطاب إنهاء الخدمة", "جالي إنهاء الخدمة على الواتس"),
            ("والشهادة الطبية", "عندي الطبية من المستشفى"),
            # A document named only by such a word needs it said.
            ("الخطاب", "معايا الخطاب اللي بعتوه"),
            # Spelling variants and prefixes.
            ("عقد الايجار", "معايا عقد الإيجار"),
            ("إيصال رقم 5000", "عندي ايصال رقم ٥٠٠٠"),
        ],
    )
    def test_mentioned_documents_pass(self, document, said) -> None:
        assert document_grounded(document, said)

    @pytest.mark.parametrize(
        ("document", "said"),
        [
            (INVENTED, STORY),
            ("كشف حساب بنكي", DOCS_ANSWER),
            ("الشهادة", DOCS_ANSWER),  # a kind of paper the client never named
            ("إيصال رقم 7000", "عندي ايصال رقم ٥٠٠٠"),  # the number is not theirs
            ("عقد العمل", "مش فاكر"),
        ],
    )
    def test_documents_the_client_never_mentioned_fail(self, document, said) -> None:
        assert not document_grounded(document, said)

    def test_lenient_rule_trusts_topic_words_the_client_said(self) -> None:
        # The chosen trade-off: only the kind of paper may be added, so if the
        # client wrote «إجازتي السنوية», «وثيقة» alone is not enough to drop it.
        assert document_grounded(INVENTED, "خدت إجازة العمل السنوية بتاعتي")


class TestGroundDocuments:
    def test_keeps_only_the_mentioned_documents(self) -> None:
        value = f"عقد العمل، كشف المرتب، {INVENTED}"
        assert ground_documents(value, DOCS_ANSWER) == "عقد العمل، كشف المرتب"

    def test_all_invented_gives_none(self) -> None:
        assert ground_documents(INVENTED, STORY) is None

    def test_unchanged_when_all_are_mentioned(self) -> None:
        value = "عقد العمل وخطاب الفصل"
        assert ground_documents(value, "معايا عقد العمل وخطاب الفصل") == value

    def test_invented_document_joined_by_and_does_not_drop_the_real_ones(self) -> None:
        value = "عقد العمل وكشف المرتب ووثيقة إجازة سنوية"
        assert ground_documents(value, DOCS_ANSWER) == "عقد العمل، كشف المرتب"

    def test_a_word_starting_with_waw_is_not_split(self) -> None:
        # «وفاة» is one word: «شهادة» alone must not survive as a document.
        value = "عقد العمل، شهادة وفاة الأب"
        assert ground_documents(value, "معايا عقد العمل وشهادة خبرة") == "عقد العمل"


# --- turn by turn ----------------------------------------------------------------


@pytest.mark.anyio
class TestTurn:
    async def test_invented_document_from_the_story_is_not_saved(self) -> None:
        out = await run_turn(
            model(facts="خصم المدير أيام إجازتي من مرتبي", documents=INVENTED),
            asked(F.FACTS),
            STORY,
        )
        assert out.state["fields"]["documents"]["status"] == "missing"
        assert "ungrounded:documents" in " ".join(out.overrides)

    async def test_invented_document_is_cut_from_a_real_list(self) -> None:
        out = await run_turn(
            model(documents=f"عقد العمل، كشف المرتب، {INVENTED}"),
            asked(F.DOCUMENTS, facts="x"),
            DOCS_ANSWER,
        )
        assert out.state["fields"]["documents"] == {
            "status": "provided",
            "value": DOCS_ANSWER,  # the client's own words, nothing invented
        }
        assert "ungrounded_part:documents" in " ".join(out.overrides)

    @pytest.mark.parametrize(
        ("said", "proposed"),
        [
            ("معايا العقد والفواتير", "العقد، فاتورة"),
            ("معايا عقد العمل ومفردات المرتب", "عقد العمل، كشف المرتب"),
            ("معايا عقد الزواج وشهادة ميلاد ابني", "عقد الزواج، شهادة ميلاد الطفل"),
        ],
    )
    async def test_reworded_document_is_not_lost(self, said, proposed) -> None:
        out = await run_turn(
            model(documents=proposed), asked(F.DOCUMENTS, facts="x"), said
        )
        assert out.state["fields"]["documents"]["value"] == said
        # The final summary, reworded the same way, does not lose it either.
        summary = summarize(out.state, proposed, [said])
        assert summary["fields"]["documents"]["value"] == said

    async def test_long_answer_with_every_document_reworded_is_not_lost(self) -> None:
        said = "معايا الكونتراكت اللي مضيته وكشوفات القبض بتاعة كل شهر"
        proposed = "عقد العمل، كشوفات المرتب"
        out = await run_turn(
            model(documents=proposed), asked(F.DOCUMENTS, facts="x"), said
        )
        assert out.state["fields"]["documents"] == {"status": "provided", "value": said}
        assert "own_words:documents" in out.overrides
        summary = summarize(out.state, proposed, [said])
        assert summary["fields"]["documents"]["value"] == said

    async def test_budget_is_cut_from_a_long_reworded_answer(self) -> None:
        out = await run_turn(
            model(documents="عقد العمل، كشوفات المرتب"),
            asked(F.DOCUMENTS, facts="x"),
            "معايا الكونتراكت اللي مضيته وكشوفات القبض، والميزانية 500 جنيه",
        )
        value = out.state["fields"]["documents"]["value"]
        assert value == "معايا الكونتراكت اللي مضيته وكشوفات القبض"

    @pytest.mark.parametrize(
        ("target", "said", "proposed"),
        [
            # No shared word: the long message is not about these documents.
            (
                F.DOCUMENTS,
                "المدير كلمني امبارح وقالي متجيش تاني وانا مش فاهم السبب",
                "عقد العمل، كشف حساب بنكي",
            ),
            # A question back to us is not an answer.
            (
                F.DOCUMENTS,
                "هو انا محتاج اجيب كشوفات القبض بتاعة كل شهر ولا مش لازم؟",
                "كشوفات المرتب",
            ),
            # The same, typed without «؟».
            (
                F.DOCUMENTS,
                "ممكن اعرف الاول هو انتو بتاخدوا كشوفات القبض ليه وبتعملوا بيها ايه",
                "كشوفات المرتب",
            ),
            (F.DOCUMENTS, "هو لازم اجيب كشوفات القبض", "كشوفات المرتب"),
            # Another question was asked, so the message is not a documents list.
            (
                F.FACTS,
                "معايا الكونتراكت اللي مضيته وكشوفات القبض بتاعة كل شهر",
                "عقد العمل، كشوفات المرتب",
            ),
        ],
    )
    async def test_long_text_that_is_not_a_documents_answer_is_not_saved(
        self, target, said, proposed
    ) -> None:
        out = await run_turn(model(documents=proposed), asked(target), said)
        assert out.state["fields"]["documents"]["value"] is None

    @pytest.mark.parametrize(
        "said",
        [
            "ممكن اجيب الكونتراكت اللي مضيته وكشوفات القبض بتاعة كل شهر",
            "هو الكونتراكت اللي مضيته وكشوفات القبض بتاعة كل شهر",
            "معايا الكونتراكت وكشوفات القبض بس مش فاهم هو رفدني ليه",
            "ممكن اعرف لو ده كفاية انا معايا الكونتراكت وكشوفات القبض",
        ],
    )
    async def test_answer_that_looks_like_a_question_is_saved(self, said) -> None:
        out = await run_turn(
            model(documents="عقد العمل، كشوفات المرتب"),
            asked(F.DOCUMENTS, facts="x"),
            said,
        )
        assert out.state["fields"]["documents"] == {"status": "provided", "value": said}

    async def test_question_naming_a_document_is_not_saved_whole(self) -> None:
        # Only the document the client named is kept, not the question's text.
        out = await run_turn(
            model(documents="عقد العمل، كشف المرتب"),
            asked(F.DOCUMENTS, facts="x"),
            "ممكن اعرف انتو محتاجين عقد العمل ومفردات المرتب ليه",
        )
        assert out.state["fields"]["documents"]["value"] == "عقد العمل"

    async def test_budget_in_the_same_answer_stays_out_of_documents(self) -> None:
        out = await run_turn(
            model(documents="العقد، فاتورة"),
            asked(F.DOCUMENTS, facts="x"),
            "معايا العقد والفواتير والميزانية 500 جنيه",
        )
        value = out.state["fields"]["documents"]["value"]
        assert value == "معايا العقد، الفواتير"

    async def test_other_question_asked_keeps_only_the_mentioned_ones(self) -> None:
        # The message answers another question, so it is not a documents list.
        out = await run_turn(
            model(documents=f"عقد العمل، {INVENTED}"),
            asked(F.FACTS),
            f"{STORY} ومعايا عقد العمل",
        )
        assert out.state["fields"]["documents"]["value"] == "عقد العمل"

    async def test_mentioned_documents_are_saved_unchanged(self) -> None:
        out = await run_turn(
            model(documents="عقد العمل وكشف المرتب"),
            asked(F.DOCUMENTS, facts="x"),
            DOCS_ANSWER,
        )
        assert out.state["fields"]["documents"] == {
            "status": "provided",
            "value": "عقد العمل وكشف المرتب",
        }
        assert "documents" not in " ".join(out.overrides)


# --- final summary ---------------------------------------------------------------


def intake_with(answers: list[str], **fields) -> dict:
    intake = new_intake_state()
    for key, value in fields.items():
        intake["fields"][key] = {"status": "provided", "value": value}
    for answer in answers:
        intake["turns"] += [
            {"role": "agent", "content": "؟", "field": None, "at": "t"},
            {"role": "client", "content": answer, "field": None, "at": "t"},
        ]
    return intake


def summarize(intake: dict, documents: str, quotes: list[str]) -> dict:
    proposal = SummaryProposal.model_validate(
        {"overview": None, "documents": {"value": documents, "evidence": quotes}}
    )
    return apply_proposal(intake, proposal, chat_messages=[], context_messages=[])


class TestSummary:
    def test_a_real_quote_does_not_carry_an_invented_document(self) -> None:
        # The quote is the client's, but it is about the leave, not a document.
        out = summarize(intake_with([STORY]), INVENTED, ["رصيد ٣٠ ايام من اجازاتي"])
        assert out["fields"]["documents"]["status"] == "not_provided"
        assert "ungrounded:documents" in out["case_summary"]["overrides"]
        assert "documents" not in out["case_summary"]["evidence"]

    def test_invented_document_is_cut_from_the_summary_list(self) -> None:
        intake = intake_with([STORY, DOCS_ANSWER])
        out = summarize(intake, f"عقد العمل، {INVENTED}", ["معايا عقد العمل"])
        assert out["fields"]["documents"] == {
            "status": "provided",
            "value": "عقد العمل",
        }
        assert "ungrounded_part:documents" in out["case_summary"]["overrides"]

    def test_turn_by_turn_value_is_kept_when_the_rewrite_is_invented(self) -> None:
        intake = intake_with([STORY, DOCS_ANSWER], documents="عقد العمل وكشف المرتب")
        out = summarize(intake, INVENTED, ["رصيد ٣٠ ايام من اجازاتي"])
        assert out["fields"]["documents"]["value"] == "عقد العمل وكشف المرتب"

    def test_partly_invented_rewrite_only_adds_to_the_turn_by_turn_value(self) -> None:
        intake = intake_with([STORY, DOCS_ANSWER], documents="عقد العمل")
        out = summarize(
            intake, f"عقد العمل، كشف المرتب، {INVENTED}", ["معايا عقد العمل"]
        )
        assert out["fields"]["documents"]["value"] == "عقد العمل، كشف المرتب"

    def test_mentioned_documents_go_through(self) -> None:
        intake = intake_with([STORY, DOCS_ANSWER])
        out = summarize(intake, "عقد العمل، كشف المرتب", ["عقد العمل وكشف المرتب"])
        assert out["fields"]["documents"]["value"] == "عقد العمل، كشف المرتب"
        assert not any("ungrounded" in o for o in out["case_summary"]["overrides"])
