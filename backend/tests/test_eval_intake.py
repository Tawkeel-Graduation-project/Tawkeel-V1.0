"""Intake evaluation script (SCRUM-429): matching, grounding, flags, both modes."""

import json
import sys
from pathlib import Path

import pytest
from services.intake.validation import _ClientText
from services.llm.providers.mock import MockLLMProvider
from services.llm.usage import EVAL, MeteredProvider, UsageContext

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import eval_intake as ev  # noqa: E402

# --- matching -----


@pytest.mark.parametrize(
    ("field", "expected", "got", "result"),
    [
        ("niche", "labor", "labor", "exact"),
        ("niche", "labor", "civil", None),
        ("urgency", "soon", "urgent", None),
        ("city", "القاهرة", "القاهره", "exact"),  # ta marbuta
        ("key_dates", "15 يناير 2026", "١٥ يناير ٢٠٢٦", "exact"),  # digits
        ("budget", "3,000 جنيه", "3000 جنيه", "fuzzy"),
        ("key_dates", "10 مايو", "١٠ ماي", "fuzzy"),  # month spellings
        ("key_dates", "15 يناير 2026", "15 يناير", None),  # year dropped
        ("key_dates", "يناير", "فبراير", None),
        ("facts", "خلاف على الإيجار مع المالك", "مع المالك خلاف الايجار", "fuzzy"),
        ("facts", "تم فصلي من العمل", "رفدني صاحب الشغل", None),  # paraphrase
        ("parties", "صاحب العمل", "عمل", "fuzzy"),  # "ال" dropped, 1 of 2 words
        ("facts", "x", None, None),
        ("facts", "x", "", None),
    ],
)
def test_match_value(field, expected, got, result) -> None:
    assert ev.match_value(field, expected, got) == result


def test_overlap_threshold_is_documented_and_applied() -> None:
    assert ev.TOKEN_OVERLAP_THRESHOLD == 0.5
    # 1 of 3 content words: below the threshold.
    assert ev.match_value("facts", "خلاف الإيجار المالك", "خلاف الجيران") is None


# --- grounding -----

CLIENT = _ClientText(["رفدني صاحب الشغل في يناير", "ميزانيتي ٣٠٠٠ جنيه"])


@pytest.mark.parametrize(
    ("field", "value", "quotes", "gold_status", "reason"),
    [
        ("facts", "رفدني صاحب الشغل", [], "provided", None),
        ("budget", "3000 جنيه", [], None, None),
        ("key_dates", "يناير 2019", [], "provided", "unsupported_number"),
        ("key_dates", "10 أبريل", [], None, "unsupported_number"),
        ("key_dates", "أبريل", [], None, "unsupported_month"),
        ("facts", "اعتداء بالضرب في المصنع", [], None, "no_source"),
        ("budget", "3000 جنيه", [], "not_provided", "contradicts_not_provided"),
        ("niche", "civil", ["القضية أحوال شخصية"], "provided", "mismatch"),
        ("niche", "personal_status", ["القضية أحوال شخصية"], None, None),
        ("urgency", "normal", [], None, None),  # no quote: nothing to contradict
    ],
)
def test_unsupported_reason(field, value, quotes, gold_status, reason) -> None:
    assert ev.unsupported_reason(field, value, CLIENT, quotes, gold_status) == reason


# --- gold, flags, one record -----


def _record(**extra) -> dict:
    return {
        "id": "T-1",
        "legal_chat": [],
        "turns": [{"role": "client", "content": "رفدني صاحب الشغل في يناير"}],
        "fields": {
            "facts": {"status": "provided", "value": "رفدني صاحب الشغل"},
            "key_dates": {"status": "provided", "value": "يناير 2019"},
            "budget": {"status": "not_provided", "value": None},
        },
        "evidence": {"facts": ["رفدني صاحب الشغل"]},
        "overview": None,
        "expected_flags": [{"field": "key_dates", "issue": "unsupported_number"}],
        **extra,
    }


def _fields(**values) -> dict:
    return {
        name: {"status": "provided", "value": v}
        if v
        else {"status": "not_provided", "value": None}
        for name, v in values.items()
    }


def test_gold_leaves_out_flagged_and_edited_values() -> None:
    g = ev.gold(_record(client_edited=["facts"]))
    assert g["completeness"] == ["key_dates"]  # the client said a date
    assert g["preservation"] == []  # facts edited, key_dates wrong on purpose
    assert g["not_provided"] == ["budget"]


def test_score_record() -> None:
    prediction = {
        "fields": _fields(facts="رفدني صاحب الشغل", key_dates="يناير", budget="500"),
        "flags": {"budget": [{"issue": "unsupported_number", "detail": "500"}]},
        "completed_naturally": True,
        "client_turns_used": 1,
        "agent_questions": 2,
    }
    d = ev.score_record(_record(), prediction)
    assert d["completeness"] == [2, 2]
    assert d["preservation"] == [1, 1]
    assert (d["exact"], d["fuzzy"]) == (1, 0)
    # budget: the client never gave one (gold not_provided).
    assert d["unsupported"] == [1, 3]
    assert d["fields"]["budget"]["unsupported"] == "contradicts_not_provided"
    assert d["flags"] == {"tp": 1, "fp": 0, "fn": 0}
    assert d["agent_flags"] == [("budget", "unsupported_number")]


def test_flags_precision_and_recall() -> None:
    # Validator raises key_dates/unsupported_number. One record expects it
    # (tp), one expects nothing (fp), one expects an extra flag (fn).
    records = [
        _record(),
        _record(id="T-2", expected_flags=[]),
        _record(
            id="T-3",
            expected_flags=[
                {"field": "key_dates", "issue": "unsupported_number"},
                {"field": "facts", "issue": "no_source"},
            ],
        ),
    ]
    empty = {"fields": {}, "flags": {}}
    m = ev.aggregate([ev.score_record(r, empty) for r in records])
    assert (m["flags"]["tp"], m["flags"]["fp"], m["flags"]["fn"]) == (2, 1, 1)
    assert m["flags"]["precision"] == pytest.approx(2 / 3, abs=1e-4)
    assert m["flags"]["recall"] == pytest.approx(2 / 3, abs=1e-4)
    assert m["completeness"]["count"] == [0, 6]


def test_reference_flags_match_the_test_set() -> None:
    """The scorer's flags are the validator's: every expected flag is found."""
    records = ev.load_test_set(ev.DEFAULT_SET)
    empty = {"fields": {}, "flags": {}}
    m = ev.aggregate([ev.score_record(r, empty) for r in records])
    assert m["flags"]["fp"] == m["flags"]["fn"] == 0
    assert m["flags"]["tp"] == sum(len(r["expected_flags"]) for r in records)


# --- score mode -----


def _write(path: Path, rows: list) -> Path:
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    return path


def test_score_mode_on_a_tiny_fixture(tmp_path, capsys) -> None:
    test_set = _write(tmp_path / "set.jsonl", [_record(), _record(id="T-2")])
    good = {
        "fields": _fields(facts="رفدني صاحب الشغل", key_dates="يناير"),
        "flags": {},
        "completed_naturally": True,
        "client_turns_used": 1,
        "provider": "mock",
        "model": "m",
    }
    preds = _write(
        tmp_path / "p.jsonl",
        [{"id": "T-1", **good}, {"id": "T-2", **good, "fields": {}}],
    )
    out = tmp_path / "out"
    code = ev.main(
        ["--mode", "score", "--test-set", str(test_set), "--predictions", str(preds)]
        + ["--out", str(out)]
    )
    assert code == 0
    results = json.loads((out / "results.json").read_text(encoding="utf-8"))
    assert results["mode"] == "score"
    assert (results["provider"], results["model"]) == ("mock", "m")
    assert results["metrics"]["completeness"]["count"] == [2, 4]
    assert results["metrics"]["preservation"]["count"] == [1, 2]
    assert results["metrics"]["completion_rate"] == 1.0
    assert not (out / "predictions.jsonl").exists()
    assert "| Required-field completeness | 50% (2/4) |" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ('{"id": "T-1", "fields": {}, "flags": {}}\n{not json\n', ":2: invalid JSON"),
        ('{"id": "T-1", "fields": {}}\n', ":1: missing flags"),
        ("[1, 2]\n", ":1: expected a JSON object"),
        ('{"id": "NOPE", "fields": {}, "flags": {}}\n', "ids not in the test set"),
        ("\n", "no records"),
    ],
)
def test_invalid_predictions_exit_2_with_a_clear_error(
    tmp_path, capsys, content, message
) -> None:
    test_set = _write(tmp_path / "set.jsonl", [_record()])
    preds = tmp_path / "p.jsonl"
    preds.write_text(content, encoding="utf-8")
    code = ev.main(
        ["--mode", "score", "--test-set", str(test_set), "--predictions", str(preds)]
    )
    assert code == 2
    assert message in capsys.readouterr().err


def test_invalid_test_set_and_missing_arguments_exit_2(tmp_path, capsys) -> None:
    bad = tmp_path / "set.jsonl"
    bad.write_text('{"id": "x"}\n', encoding="utf-8")
    assert ev.main(["--mode", "score", "--test-set", str(bad)]) == 2
    assert "missing turns" in capsys.readouterr().err
    assert ev.main(["--mode", "score"]) == 2
    assert "needs --predictions" in capsys.readouterr().err
    assert ev.main(["--test-set", str(tmp_path / "none.jsonl")]) == 2


# --- replay mode, mock provider, no network -----


@pytest.fixture
def mock_provider(monkeypatch, usage_meter):
    provider = MeteredProvider(MockLLMProvider(), UsageContext(purpose=EVAL))
    ledger = ev._RecordingLedger()
    monkeypatch.setattr(ev, "build_provider", lambda: (provider, ledger))
    return provider


@pytest.mark.anyio
async def test_replay_two_records_through_the_intake_service(
    mock_provider, usage_meter
) -> None:
    records = ev.load_test_set(ev.DEFAULT_SET)[:2]
    rows = await ev.replay(mock_provider, records)
    assert [r["id"] for r in rows] == ["IT-01", "IT-02"]
    for row in rows:
        assert row["complete"] is True
        assert row["summary_source"]  # the summary step ran
        assert set(row["fields"]) == set(ev.FIELD_NAMES)
    assert rows[0]["client_turns_used"] == 2
    assert usage_meter.ledger.entries  # metered ...
    assert {e.context.purpose for e in usage_meter.ledger.entries} == {EVAL}


def test_replay_main_writes_predictions_and_results(
    mock_provider, tmp_path, capsys
) -> None:
    test_set = _write(tmp_path / "set.jsonl", ev.load_test_set(ev.DEFAULT_SET)[:2])
    out = tmp_path / "out"
    assert ev.main(["--test-set", str(test_set), "--out", str(out)]) == 0
    preds = ev.load_predictions(out / "predictions.jsonl", ev.load_test_set(test_set))
    assert list(preds) == ["IT-01", "IT-02"]
    results = json.loads((out / "results.json").read_text(encoding="utf-8"))
    assert results["mode"] == "replay"
    assert results["provider"] == "mock"
    assert {"git_commit", "timestamp", "temperature", "usage"} <= results.keys()
    assert "### Intake eval: mock" in capsys.readouterr().out

    # Re-scoring the saved run gives the same metrics without the model.
    rescored = tmp_path / "rescored"
    code = ev.main(
        ["--mode", "score", "--test-set", str(test_set)]
        + ["--predictions", str(out / "predictions.jsonl"), "--out", str(rescored)]
    )
    assert code == 0
    again = json.loads((rescored / "results.json").read_text(encoding="utf-8"))
    assert again["metrics"] == results["metrics"]
