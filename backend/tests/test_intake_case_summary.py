"""Case summary generation at the end of intake (SCRUM-338).

The model is scripted: each test pins down what the *code* does with a
summary proposal (evidence gating, never inventing, fallback, citations), and
how the summary flows into edit, approval and the API.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from services.intake import service as intake_svc
from services.intake import summary as summary_svc
from services.intake.agent import CLIENT_FINISH_TEXT, new_intake_state
from services.intake.case_summary import (
    MAX_CITED_ARTICLES,
    SUMMARY_VERSION,
    SummaryProposal,
    apply_proposal,
    build_messages,
    cited_articles,
    fallback_summary,
    generate_case_summary,
)
from services.intake.evidence import normalize_for_match, quote_in_messages
from services.intake.fields import ALL_FIELDS
from services.intake.service import close_if_abandoned, take_turn
from services.intake.summary import (
    SummaryConflictError,
    SummaryValidationError,
    approve_summary,
    review_values,
    update_summary,
)
from services.llm.providers.mock import MockLLMProvider
from sqlalchemy.orm import Session

CHAT = [
    {"role": "user", "content": "صاحب الشغل رفدني من غير إنذار", "citations": []},
    {
        "role": "assistant",
        "content": "وفقاً للمادة 111 من قانون العمل يجب الإخطار",
        "citations": [
            {"id": "c1", "sourceName": "قانون العمل", "articleNumber": "111"},
            {"id": "c2", "sourceName": "قانون العمل", "articleNumber": "111"},
            {"id": "c3", "source_name": "قانون العمل", "article_number": "69"},
        ],
    },
]


def intake_with(answers: dict[str, str], **fields) -> dict:
    """An intake whose client turns are ``answers`` and fields ``fields``."""
    intake = new_intake_state()
    for key, value in fields.items():
        intake["fields"][key] = (
            {"status": "provided", "value": value}
            if value is not None
            else {"status": "not_provided", "value": None}
        )
    for field, answer in answers.items():
        intake["turns"] += [
            {"role": "agent", "content": "؟", "field": field, "at": "t"},
            {"role": "client", "content": answer, "field": None, "at": "t"},
        ]
    return intake


def proposal(overview=None, **fields) -> SummaryProposal:
    return SummaryProposal.model_validate(
        {
            "overview": overview,
            **{k: {"value": v[0], "evidence": v[1]} for k, v in fields.items()},
        }
    )


def merge(intake, prop, chat=("صاحب الشغل رفدني من غير إنذار",)):
    return apply_proposal(intake, prop, chat_messages=list(chat), context_messages=CHAT)


# --- evidence matching ---------------------------------------------------------


class TestEvidence:
    def test_normalizes_spelling_variants(self) -> None:
        assert normalize_for_match("إِنْذَار، ١٢ يناير!") == "انذار 12 يناير"
        assert normalize_for_match("القاهرة") == normalize_for_match("القاهره")
        assert normalize_for_match("مستشفى") == normalize_for_match("مستشفي")

    @pytest.mark.parametrize(
        "quote",
        ["رفدني من غير إنذار", "رفدني من غير انذار.", "  رفدني   من غير إنذار "],
    )
    def test_quote_found_despite_spacing_and_hamza(self, quote) -> None:
        assert quote_in_messages(quote, ["صاحب الشغل رفدني من غير إنذار"])

    @pytest.mark.parametrize(
        "quote",
        [
            "فصلني تعسفياً",  # paraphrase, not the client's words
            "رفد",  # part of a word only
            "من",  # too short to prove anything
            "",
        ],
    )
    def test_paraphrases_and_fragments_are_not_evidence(self, quote) -> None:
        assert not quote_in_messages(quote, ["صاحب الشغل رفدني من غير إنذار"])


# --- cited articles --------------------------------------------------------------


class TestCitedArticles:
    def test_copied_from_assistant_answers_and_deduplicated(self) -> None:
        assert cited_articles(CHAT) == [
            {"source_name": "قانون العمل", "article_number": "111", "title": None},
            {"source_name": "قانون العمل", "article_number": "69", "title": None},
        ]

    def test_ignores_client_messages_empty_and_bad_entries(self) -> None:
        messages = [
            {"role": "user", "citations": [{"sourceName": "x"}]},
            {"role": "assistant", "citations": [{}, "bad", {"id": "only-id"}]},
        ]
        assert cited_articles(messages) == []

    def test_capped(self) -> None:
        many = [
            {"role": "assistant", "citations": [{"articleNumber": str(i)}]}
            for i in range(MAX_CITED_ARTICLES + 5)
        ]
        assert len(cited_articles(many)) == MAX_CITED_ARTICLES

    def test_no_passage_text_is_kept(self) -> None:
        messages = [
            {
                "role": "assistant",
                "citations": [{"sourceName": "قانون", "text": "نص طويل"}],
            }
        ]
        assert "text" not in cited_articles(messages)[0]


# --- code decides ----------------------------------------------------------------


class TestApplyProposal:
    def test_supported_rewrite_replaces_the_draft(self) -> None:
        intake = intake_with(
            {"city": "في المنصورة، لا آسف قصدي طنطا"}, city="المنصورة لا طنطا"
        )
        out = merge(intake, proposal(city=("طنطا", ["قصدي طنطا"])))
        assert out["fields"]["city"] == {"status": "provided", "value": "طنطا"}
        assert out["case_summary"]["evidence"]["city"] == ["قصدي طنطا"]
        assert "rewrote:city" in out["case_summary"]["overrides"]

    def test_unsupported_rewrite_keeps_the_draft(self) -> None:
        intake = intake_with({"city": "طنطا"}, city="طنطا")
        out = merge(intake, proposal(city=("القاهرة", ["أسكن في القاهرة"])))
        assert out["fields"]["city"]["value"] == "طنطا"
        assert "city" not in out["case_summary"]["evidence"]
        assert "unsupported_quote:city" in out["case_summary"]["overrides"]
        assert "kept_draft:city" in out["case_summary"]["overrides"]

    def test_provided_value_is_never_dropped(self) -> None:
        intake = intake_with({"budget": "3000 جنيه"}, budget="3000 جنيه")
        out = merge(intake, proposal(budget=(None, [])))
        assert out["fields"]["budget"] == {"status": "provided", "value": "3000 جنيه"}

    def test_supported_fill_of_a_declined_field(self) -> None:
        """The client mentioned it elsewhere (here: in the legal chat)."""
        intake = intake_with({"parties": "مش عارف"}, parties=None)
        out = merge(intake, proposal(parties=("صاحب الشغل", ["صاحب الشغل"])))
        assert out["fields"]["parties"] == {
            "status": "provided",
            "value": "صاحب الشغل",
        }
        assert "filled:parties" in out["case_summary"]["overrides"]

    def test_nothing_is_provided_without_evidence(self) -> None:
        intake = intake_with({}, facts="رفدني")
        out = merge(intake, proposal(city=("القاهرة", [])))
        assert out["fields"]["city"] == {"status": "not_provided", "value": None}

    @pytest.mark.parametrize("unknown", ["غير معروف", "لا أعرف", "مش عارف.", "N/A"])
    def test_unknown_values_are_not_facts(self, unknown) -> None:
        intake = intake_with({"budget": "مش عارف"}, budget=None)
        out = merge(intake, proposal(budget=(unknown, ["مش عارف"])))
        assert out["fields"]["budget"] == {"status": "not_provided", "value": None}

    def test_niche_and_urgency_must_be_valid_keys(self) -> None:
        intake = intake_with(
            {"facts": "رفدني من غير إنذار"}, niche="labor", urgency="soon"
        )
        out = merge(
            intake,
            proposal(
                niche=("employment", ["رفدني"]),
                urgency=("very urgent", ["رفدني"]),
            ),
        )
        assert out["fields"]["niche"]["value"] == "labor"
        assert out["fields"]["urgency"]["value"] == "soon"
        overrides = out["case_summary"]["overrides"]
        assert {"invalid_value:niche", "invalid_value:urgency"} <= set(overrides)

    def test_missing_fields_end_not_provided(self) -> None:
        out = merge(intake_with({}), proposal())
        for f in ALL_FIELDS:
            assert out["fields"][f.value] == {"status": "not_provided", "value": None}

    @pytest.mark.parametrize(
        "overview,expected",
        [
            (
                "عامل فُصل دون إخطار في يناير ويطلب تعويضاً.",
                "عامل فُصل دون إخطار في يناير ويطلب تعويضاً.",
            ),
            ("A worker was dismissed.", None),  # not Arabic
            ("ا" * 1201, None),  # too long
            ("   ", None),
        ],
    )
    def test_overview_is_checked(self, overview, expected) -> None:
        out = merge(intake_with({}), proposal(overview=overview))
        assert out["case_summary"]["overview"] == expected

    def test_input_is_not_mutated_and_metadata_is_complete(self) -> None:
        intake = intake_with({"city": "طنطا"}, city="طنطا")
        before = json.dumps(intake, ensure_ascii=False)
        out = merge(intake, proposal(city=("طنطا", ["طنطا"])))
        assert json.dumps(intake, ensure_ascii=False) == before
        meta = out["case_summary"]
        assert meta["version"] == SUMMARY_VERSION
        assert meta["source"] == "generated"
        assert meta["client_edited"] == []
        assert len(meta["cited_articles"]) == 2

    def test_quotes_are_capped_per_field(self) -> None:
        answer = "طنطا طنطا الغربية محافظة الغربية مدينة طنطا"
        intake = intake_with({"city": answer}, city="طنطا")
        quotes = ["طنطا", "طنطا الغربية", "محافظة الغربية", "مدينة طنطا"]
        out = merge(intake, proposal(city=("طنطا", quotes)))
        assert len(out["case_summary"]["evidence"]["city"]) == 3


# --- prompt and model call ------------------------------------------------------


@pytest.mark.anyio
class TestGeneration:
    def test_prompt_has_client_words_but_not_assistant_answers(self) -> None:
        intake = intake_with({"city": "طنطا"}, city="طنطا")
        msgs = build_messages(intake, ["صاحب الشغل رفدني"])
        user = msgs[1].content
        assert "رفدني" in user and "طنطا" in user
        assert "المادة 111" not in user
        assert "<client_chat>" in user and "<conversation_history>" in user
        assert "UNTRUSTED DATA" in msgs[0].content
        assert "COPIED EXACTLY" in msgs[0].content

    async def test_model_proposal_is_applied(self) -> None:
        intake = intake_with({"city": "طنطا"}, city="طنطا")
        reply = json.dumps(
            {
                "overview": "عامل في طنطا فُصل دون إنذار.",
                "facts": {
                    "value": "رفده صاحب العمل دون إنذار",
                    "evidence": ["رفدني من غير إنذار"],
                },
            },
            ensure_ascii=False,
        )
        out = await generate_case_summary(
            MockLLMProvider(default_response=reply), intake, CHAT
        )
        assert out["case_summary"]["source"] == "generated"
        assert out["fields"]["facts"]["value"] == "رفده صاحب العمل دون إنذار"
        assert out["case_summary"]["overview"] == "عامل في طنطا فُصل دون إنذار."

    async def test_model_failure_falls_back_to_turn_values(self) -> None:
        intake = intake_with({"city": "طنطا"}, city="طنطا")
        out = await generate_case_summary(
            MockLLMProvider(default_response="not json"), intake, CHAT
        )
        meta = out["case_summary"]
        assert meta["source"] == "fallback"
        assert meta["overview"] is None
        assert meta["overrides"] == ["fallback:model_failed"]
        assert out["fields"]["city"]["value"] == "طنطا"
        assert out["fields"]["facts"]["status"] == "not_provided"
        assert len(meta["cited_articles"]) == 2  # still copied


# --- workflow wiring -------------------------------------------------------------


def run(intake, *, phase="INTAKE", status="running"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        kind="intake",
        status=status,
        case_id=None,
        conversation_id=uuid.uuid4(),
        state={"phase": phase, "context": {"messages": CHAT}, "intake": intake},
        created_at=datetime.now(UTC),
    )


def almost_done() -> dict:
    """Every field answered except preferred_times, which was just asked."""
    intake = intake_with(
        {"facts": "رفدني من غير إنذار"},
        **{f.value: "x" for f in ALL_FIELDS if f.value != "preferred_times"},
    )
    intake["turns"].append(
        {"role": "agent", "content": "؟", "field": "preferred_times", "at": "t"}
    )
    intake["asked"] = {"preferred_times": 1}
    intake["agent_questions"] = 8
    return intake


@pytest.mark.anyio
class TestWorkflow:
    async def _final_turn(self, provider, message="بعد الخامسة"):
        r = run(almost_done())
        with (
            patch.object(intake_svc, "get_run", return_value=r),
            patch.object(intake_svc, "log_event") as log_event,
            patch("services.workflows.service.log_event"),
        ):
            saved, outcome = await take_turn(
                Mock(spec=Session),
                provider,
                r.id,
                actor_id=uuid.uuid4(),
                client_message=message,
            )
        return saved, outcome, log_event

    async def test_final_turn_generates_the_summary(self) -> None:
        turn = json.dumps(
            {"fields": {"preferred_times": "بعد الخامسة"}, "action": "finish"},
            ensure_ascii=False,
        )
        summary = json.dumps(
            {
                "overview": "عامل فُصل دون إنذار.",
                "facts": {
                    "value": "رفدني من غير إنذار",
                    "evidence": ["رفدني من غير إنذار"],
                },
            },
            ensure_ascii=False,
        )
        saved, outcome, log_event = await self._final_turn(
            MockLLMProvider(response_sequence=[turn, summary])
        )
        assert outcome.complete
        intake = saved.state["intake"]
        assert intake["case_summary"]["source"] == "generated"
        assert intake["case_summary"]["overview"] == "عامل فُصل دون إنذار."
        assert saved.state["phase"] == "SUMMARY_REVIEW"
        audit = log_event.call_args.kwargs["after"]["summary"]
        assert audit["source"] == "generated"
        assert audit["has_overview"] is True
        # Audit records how, never the client's words.
        assert "رفدني" not in json.dumps(audit, ensure_ascii=False)

    async def test_no_second_wait_when_the_agent_model_failed(self) -> None:
        provider = MockLLMProvider(default_response="not json")
        saved, outcome, _ = await self._final_turn(provider)
        assert outcome.complete  # raw answer stored for the asked field
        meta = saved.state["intake"]["case_summary"]
        assert meta["source"] == "fallback"
        assert meta["overrides"] == ["fallback:model_unavailable"]

    @pytest.mark.parametrize("finish", ["خلاص", "كفاية", CLIENT_FINISH_TEXT])
    async def test_finishing_early_still_gets_the_ai_summary(self, finish) -> None:
        """SCRUM-689: a finish message skips the agent's model call; that is not
        a model failure, so the summary is still written by the model."""
        summary = json.dumps({"overview": "عامل فُصل دون إنذار."}, ensure_ascii=False)
        provider = MockLLMProvider(response_sequence=[summary])
        saved, outcome, log_event = await self._final_turn(provider, message=finish)
        assert outcome.complete
        meta = saved.state["intake"]["case_summary"]
        assert meta["source"] == "generated"
        assert meta["overview"] == "عامل فُصل دون إنذار."
        after = log_event.call_args.kwargs["after"]
        assert after["model_skipped"] is True

    async def test_finishing_early_with_the_model_down_falls_back(self) -> None:
        """SCRUM-689: the summary call itself fails, and the log says so."""
        provider = MockLLMProvider(default_response="not json")
        saved, outcome, _ = await self._final_turn(provider, message="خلاص")
        assert outcome.complete
        meta = saved.state["intake"]["case_summary"]
        assert meta["source"] == "fallback"
        assert meta["overrides"] == ["fallback:model_failed"]

    def test_abandoned_intake_gets_a_fallback_summary(self) -> None:
        intake = almost_done()
        old = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        for t in intake["turns"]:
            t["at"] = old
        r = run(intake)
        with (
            patch.object(intake_svc, "get_run", return_value=r),
            patch.object(intake_svc, "log_event"),
            patch("services.workflows.service.log_event"),
        ):
            out = close_if_abandoned(Mock(spec=Session), r, actor_id=uuid.uuid4())
        meta = out.state["intake"]["case_summary"]
        assert meta["source"] == "fallback"
        assert meta["overrides"] == ["fallback:abandoned"]


# --- review, edit and approval ---------------------------------------------------


def reviewed() -> SimpleNamespace:
    intake = merge(
        intake_with({"city": "طنطا"}, facts="رفدني", city="طنطا", niche="labor"),
        proposal(
            overview="عامل في طنطا فُصل.",
            city=("طنطا", ["طنطا"]),
        ),
    )
    intake["complete"] = True
    for f in ("parties", "key_dates", "urgency", "budget"):
        intake["fields"][f] = {"status": "provided", "value": "x"}
    intake["fields"]["urgency"]["value"] = "soon"
    return run(intake, phase="SUMMARY_REVIEW", status="awaiting_approval")


class TestReviewAndApproval:
    def _patch(self, r):
        return patch.object(summary_svc, "get_run", return_value=r)

    def test_review_values_include_the_overview(self) -> None:
        values = review_values(reviewed().state["intake"])
        assert values["overview"] == "عامل في طنطا فُصل."
        assert set(values) == {f.value for f in ALL_FIELDS} | {"overview"}

    def test_editing_a_field_drops_its_evidence(self) -> None:
        r = reviewed()
        with self._patch(r), patch.object(summary_svc, "log_event") as log_event:
            update_summary(
                Mock(spec=Session), r.id, {"city": "المحلة"}, actor_id=uuid.uuid4()
            )
        meta = r.state["intake"]["case_summary"]
        assert "city" not in meta["evidence"]
        assert meta["client_edited"] == ["city"]
        assert log_event.call_args.kwargs["after"] == {"changed_fields": ["city"]}

    def test_client_can_edit_or_clear_the_overview(self) -> None:
        r = reviewed()
        with self._patch(r), patch.object(summary_svc, "log_event"):
            update_summary(
                Mock(spec=Session), r.id, {"overview": "نص جديد"}, actor_id=uuid.uuid4()
            )
            assert r.state["intake"]["case_summary"]["overview"] == "نص جديد"
            update_summary(
                Mock(spec=Session), r.id, {"overview": "  "}, actor_id=uuid.uuid4()
            )
        meta = r.state["intake"]["case_summary"]
        assert meta["overview"] is None
        assert meta["client_edited"] == ["overview"]

    def test_overview_too_long_is_rejected(self) -> None:
        r = reviewed()
        with self._patch(r), pytest.raises(SummaryValidationError):
            update_summary(
                Mock(spec=Session),
                r.id,
                {"overview": "ا" * 1201},
                actor_id=uuid.uuid4(),
            )

    def test_approval_snapshot_carries_overview_and_articles(self) -> None:
        r = reviewed()
        seen = review_values(r.state["intake"])
        with (
            self._patch(r),
            patch.object(summary_svc, "log_event"),
            patch("services.workflows.service.log_event"),
        ):
            approve_summary(Mock(spec=Session), r.id, seen, actor_id=uuid.uuid4())
        snap = r.state["summary"]
        assert snap["overview"] == "عامل في طنطا فُصل."
        assert snap["cited_articles"][0]["article_number"] == "111"
        assert "evidence" not in snap  # the lawyer gets the summary, not the audit

    def test_approval_must_match_the_overview_too(self) -> None:
        r = reviewed()
        seen = {**review_values(r.state["intake"]), "overview": "شيء آخر"}
        with self._patch(r), pytest.raises(SummaryConflictError):
            approve_summary(Mock(spec=Session), r.id, seen, actor_id=uuid.uuid4())

    def test_intake_from_before_scrum_338_still_approves(self) -> None:
        r = reviewed()
        del r.state["intake"]["case_summary"]
        seen = review_values(r.state["intake"])
        assert seen["overview"] is None
        with (
            self._patch(r),
            patch.object(summary_svc, "log_event"),
            patch("services.workflows.service.log_event"),
        ):
            approve_summary(Mock(spec=Session), r.id, seen, actor_id=uuid.uuid4())
        assert r.state["summary"]["overview"] is None
        assert r.state["summary"]["cited_articles"] == []


def test_fallback_summary_shape() -> None:
    out = fallback_summary(intake_with({}), CHAT, reason="abandoned")
    assert out["case_summary"]["source"] == "fallback"
    assert out["case_summary"]["evidence"] == {}


def test_api_response_includes_the_case_summary() -> None:
    from app.client.schemas import IntakeResponse

    data = IntakeResponse.from_workflow(reviewed()).model_dump()
    summary = data["case_summary"]
    assert summary["source"] == "generated"
    assert summary["overview"] == "عامل في طنطا فُصل."
    assert summary["evidence"]["city"] == ["طنطا"]
    assert summary["cited_articles"][0] == {
        "source_name": "قانون العمل",
        "article_number": "111",
        "title": None,
    }
    running = IntakeResponse.from_workflow(run(new_intake_state())).model_dump()
    assert running["case_summary"] is None
