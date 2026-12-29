"""SCRUM-537: scoring of answer quality with vs. without redaction.

The model run itself needs Ollama and a database; these tests check the set
and the parts that turn answers into numbers.
"""

import argparse
from types import SimpleNamespace

import pytest
from services.llm.models import LLMMessage, MessageRole
from services.llm.redaction.detector_rules import RuleBasedDetector

import scripts.eval_redaction_quality as script
from scripts.eval_redaction_quality import (
    DEFAULT_SET,
    MODES,
    PAIRS,
    ModeResult,
    SpyFilter,
    compare,
    count_placeholders,
    identifiers_sent,
    law_text_hidden,
    load_questions,
    require_local,
    right_article,
    summarize,
)

LAW = "قانون العمل رقم 14 لسنة 2025"
RESERVED = ("example.com", "example.org", "example.net")


def answered(*articles: str) -> ModeResult:
    return ModeResult(status="answered", articles=[f"{LAW}|{a}" for a in articles])


def graded(result: ModeResult, ok: bool, changed: bool = True) -> ModeResult:
    result.right_article, result.prompt_changed = ok, changed
    return result


def test_the_quality_set_is_answerable_labour_questions_with_identifiers() -> None:
    rows = load_questions(DEFAULT_SET, ["chat_question"])
    assert len(rows) == 35
    assert len({row["base_id"] for row in rows}) == 35
    for row in rows:
        assert row["law"] == LAW and row["relevant_articles"]
        assert row["lawyer_verified"] is False
        assert [s["type"] for s in row["spans"]][0] == "person"
        for span in row["spans"]:
            assert row["text"][span["start"] : span["end"]] == span["text"]
            if span["type"] == "email":
                assert span["text"].endswith(RESERVED)


def test_a_set_with_kinds_is_filtered_by_kind(tmp_path) -> None:
    path = tmp_path / "set.jsonl"
    path.write_text(
        '{"id": "a", "kind": "chat_question", "text": "x", "spans": []}\n'
        '{"id": "b", "kind": "case_note", "text": "y", "spans": []}\n',
        encoding="utf-8",
    )
    assert [r["id"] for r in load_questions(path, ["chat_question"])] == ["a"]


def test_right_article_needs_the_same_law_and_a_gold_number() -> None:
    row = {"law": LAW, "relevant_articles": ["117", "119"]}
    assert right_article([f"{LAW}|65", f"{LAW}|119"], row) is True
    assert right_article([f"{LAW}|65"], row) is False
    assert right_article(["قانون العمل رقم 12 لسنة 2003|119"], row) is False
    assert right_article([f"{LAW} (مواد الإصدار)|119"], row) is False
    assert right_article([], {"law": LAW}) is None


def test_right_article_scores_issuing_articles_apart() -> None:
    row = {"law": LAW, "relevant_articles": ["issuing:1"]}
    assert right_article([f"{LAW} (مواد الإصدار)|1"], row) is True
    assert right_article([f"{LAW}|1"], row) is False


def test_placeholders_left_in_an_answer_are_counted() -> None:
    assert count_placeholders("يحق لـ [شخص_1] التعويض، تواصل على [هاتف_2].") == 2
    assert count_placeholders("رقمك القومي [رقم_قومي_1] وعنوانك عنوان_3") == 2
    assert count_placeholders("يحق للعامل التعويض طبقاً للمادة 165.") == 0


def test_law_text_hidden_counts_identifiers_inside_articles() -> None:
    chunks = [
        SimpleNamespace(text="يلتزم صاحب العمل بأداء الأجر."),
        SimpleNamespace(text="للتواصل: 01012345678"),
    ]
    assert law_text_hidden(chunks, RuleBasedDetector()) == 1


def test_compare_same_and_different_articles() -> None:
    same = compare(answered("165", "148"), answered("148", "165"))
    assert same == {
        "same_status": True,
        "both_answered": True,
        "same_articles": True,
        "jaccard": 1.0,
    }
    half = compare(answered("165", "148"), answered("165"))
    assert (half["same_articles"], half["jaccard"]) == (False, 0.5)


def test_compare_when_one_run_did_not_answer() -> None:
    result = compare(answered("165"), ModeResult(status="no_source"))
    assert result == {
        "same_status": False,
        "both_answered": False,
        "same_articles": False,
        "jaccard": None,
    }


def test_identifiers_sent_finds_exact_text_only() -> None:
    spans = [
        {"type": "person", "text": "محمود سعيد عبد الله"},
        {"type": "phone", "text": "01012345678"},
    ]
    sent = [
        [LLMMessage(role=MessageRole.USER, content="أنا [شخص_1] ورقمي 01012345678")]
    ]
    assert identifiers_sent(spans, sent) == ["phone"]


def test_spy_records_what_was_sent_and_whether_it_changed() -> None:
    class Inner:
        def __init__(self, replace: str) -> None:
            self.replace = replace

        def prepare(self, messages):
            out = [
                m.model_copy(
                    update={"content": m.content.replace(self.replace, "[شخص_1]")}
                )
                for m in messages
            ]
            return SimpleNamespace(messages=out)

    messages = [
        LLMMessage(role=MessageRole.SYSTEM, content="أجب من المصادر فقط."),
        LLMMessage(role=MessageRole.USER, content="أنا هالة منصور"),
    ]
    spy = SpyFilter(Inner("هالة منصور"))
    spy.prepare(messages)
    assert spy.changed is True
    assert spy.sent[0][1].content == "أنا [شخص_1]"

    spy = SpyFilter(Inner("اسم غير موجود"))
    spy.prepare(messages)
    assert spy.changed is False
    spy.reset()
    assert (spy.sent, spy.changed) == ([], False)


def test_summary_counts_per_mode_and_pair() -> None:
    def record(a: ModeResult, b: ModeResult, r: ModeResult) -> dict:
        modes = dict(zip(MODES, (a, b, r), strict=True))
        return {
            "modes": {m: vars(x) for m, x in modes.items()},
            "pairs": {f"{x}~{y}": compare(modes[x], modes[y]) for x, y in PAIRS},
        }

    leaky = graded(answered("165"), True)
    leaky.placeholders_left = 1
    leaky.identifiers_sent = ["phone"]
    leaky.law_text_hidden = 2
    records = [
        record(
            graded(answered("165"), True),
            graded(answered("165"), True),
            graded(answered("165"), True, changed=False),
        ),
        record(
            graded(answered("165"), True),
            graded(answered("165", "148"), True),
            leaky,
        ),
        record(
            graded(answered("124"), True),
            graded(answered("124"), True),
            graded(ModeResult(status="no_source"), False),
        ),
    ]
    summary = summarize(records)
    assert summary["questions"] == 3
    assert summary["modes"]["plain_a"]["answered"] == 3
    assert summary["modes"]["plain_a"]["right_article"] == 3
    redacted = summary["modes"]["redacted"]
    assert redacted["statuses"] == {"answered": 2, "no_source": 1}
    assert (redacted["right_article"], redacted["graded"]) == (2, 3)
    assert redacted["answers_with_placeholders"] == 1
    assert redacted["questions_with_prompt_changed"] == 2
    assert redacted["questions_with_identifiers_sent"] == 1
    assert redacted["questions_with_law_text_hidden"] == 1
    assert summary["prompt_changed_only"] == {
        "questions": 2,
        "plain_a": 2,
        "plain_b": 2,
        "redacted": 1,
        "graded": {"plain_a": 2, "plain_b": 2, "redacted": 2},
    }
    assert summary["pairs"]["plain_a~plain_b"] == {
        "same_status": 3,
        "compared": 3,
        "both_answered": 3,
        "same_articles": 2,
        "mean_jaccard": round((1 + 0.5 + 1) / 3, 3),
    }
    assert summary["pairs"]["plain_a~redacted"]["same_status"] == 2


# --- review (#581, Mostafa) ----------------------------------------------------


@pytest.mark.parametrize(
    "base", ["http://localhost:11434", "http://127.0.0.1:11434/v1", "http://[::1]:1"]
)
def test_plain_modes_run_against_this_machine(base: str) -> None:
    require_local(base)


@pytest.mark.parametrize(
    "base", ["https://api.openai.com/v1", "http://10.0.0.5:11434", "http://evil.test"]
)
def test_plain_modes_refuse_a_remote_model(base: str) -> None:
    with pytest.raises(ValueError, match="not on this machine"):
        require_local(base)


def test_two_failures_are_not_an_agreement() -> None:
    timeout = ModeResult(status="failed:timeout")
    assert compare(timeout, ModeResult(status="failed:timeout"))["same_status"] is None
    assert compare(answered("165"), timeout)["same_status"] is None


def test_failed_calls_are_counted_and_not_graded() -> None:
    def record(a: ModeResult, b: ModeResult, r: ModeResult) -> dict:
        modes = dict(zip(MODES, (a, b, r), strict=True))
        return {
            "modes": {m: vars(x) for m, x in modes.items()},
            "pairs": {f"{x}~{y}": compare(modes[x], modes[y]) for x, y in PAIRS},
        }

    failed = ModeResult(status="failed:rate_limited", prompt_changed=True)
    summary = summarize(
        [record(graded(answered("165"), True), graded(answered("165"), True), failed)]
    )
    redacted = summary["modes"]["redacted"]
    assert (redacted["failed"], redacted["graded"], redacted["right_article"]) == (
        1,
        0,
        0,
    )
    assert summary["prompt_changed_only"]["graded"]["redacted"] == 0
    pair = summary["pairs"]["plain_a~redacted"]
    assert (pair["same_status"], pair["compared"]) == (0, 0)


@pytest.mark.anyio
async def test_a_remote_model_fails_before_any_change_and_restores_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from services.llm import outbound

    before = object()
    monkeypatch.setattr(outbound, "_filter", before)
    monkeypatch.delenv("REDACTION_HMAC_KEY", raising=False)
    monkeypatch.delenv("REDACTION_ENCRYPTION_KEY", raising=False)
    args = argparse.Namespace(
        api_base="https://api.openai.com/v1",
        no_clarification=False,
        min_score=None,
    )
    with pytest.raises(ValueError, match="not on this machine"):
        await script.run(args)
    assert outbound.get_outbound_filter() is before
    assert "REDACTION_HMAC_KEY" not in script.os.environ
