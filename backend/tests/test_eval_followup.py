"""SCRUM-574: scoring of follow-up retrieval with and without the rewrite.

The run needs SCRUM-573, Ollama and a database; these tests check the parts
that turn search results into numbers, and that every gold article exists.
"""

import asyncio
from types import SimpleNamespace

import pytest
from services.llm.exceptions import ProviderTimeoutError, ProviderUnavailableError

from scripts.eval_followup import (
    BACKEND_DIR,
    DEFAULT_SET,
    ISSUING_SUFFIX,
    LAW,
    ReasonRecorder,
    chat_view,
    fallback_reason,
    gold_keys,
    law_articles,
    law_search,
    load_cases,
    missing_gold,
    model_errors,
    provider_key,
    rank_of_gold,
    summarize,
    write_report,
)
from scripts.load_corpus import read_corpus

OLD = "قانون العمل رقم 12 لسنة 2003"


def chunk(source: str, article: str) -> SimpleNamespace:
    return SimpleNamespace(source_name=source, article_number=article)


def test_every_gold_article_is_in_law_14_2025() -> None:
    stored = {
        (a.source_name, a.article_number)
        for a in read_corpus(BACKEND_DIR / "data" / "laws" / "labor-14-2025.jsonl")
    }
    cases = load_cases(DEFAULT_SET)
    assert len(cases) == 22
    for case in cases:
        assert gold_keys(case) <= stored, case["id"]


def test_gold_keys_tell_issuing_from_body_articles() -> None:
    case = {
        "gold": [
            {"part": "code", "article": "90"},
            {"part": "promulgation", "article": "1"},
        ]
    }
    assert gold_keys(case) == {(LAW, "90"), (LAW + ISSUING_SUFFIX, "1")}


def test_only_law_14_2025_is_scored_and_cut_to_five() -> None:
    found = [(chunk(OLD, "33"), 0.1)] + [chunk(LAW, str(n)) for n in range(1, 8)]
    assert law_articles(found) == [(LAW, str(n)) for n in range(1, 6)]


def test_rank_of_gold() -> None:
    found = [(LAW, "1"), (LAW + ISSUING_SUFFIX, "90"), (LAW, "90")]
    assert rank_of_gold(found, {(LAW, "90")}) == 3
    assert rank_of_gold(found, {(LAW, "7")}) is None


def test_summary_by_query_and_category() -> None:
    def record(category: str, alone, rewrite, joined, method="model", followup="س"):
        ranks = {"alone": alone, "rewrite": rewrite, "joined": joined}
        return {
            "category": category,
            "followup": followup,
            "rewrite_method": method,
            "detector_agrees": True,
            "queries": {
                q: {
                    "query": followup if q != "joined" else "x",
                    "rank": r,
                    "chat": {"rank": r if r and r <= 3 else None, "refused": False},
                }
                for q, r in ranks.items()
            },
        }

    records = [
        record("ellipsis", None, 1, 2),
        record("ellipsis", 4, 2, None, method="joined"),
        record("standalone", 1, 1, 1, method="standalone"),
    ]
    summary = summarize(records)
    assert summary["overall"]["alone"] == {
        "hit_at_3": 1,
        "hit_at_5": 2,
        "chat_hit": 1,
        "chat_refused": 0,
    }
    assert summary["overall"]["rewrite"]["hit_at_3"] == 3
    assert summary["overall"]["rewrite"]["chat_hit"] == 3
    assert summary["by_category"]["ellipsis"]["joined"] == {
        "hit_at_3": 1,
        "hit_at_5": 1,
        "chat_hit": 1,
        "chat_refused": 0,
    }
    assert summary["rewrite_methods"] == {"joined": 1, "model": 1, "standalone": 1}
    assert (summary["standalone_unchanged"], summary["standalone_cases"]) == (1, 1)
    assert summary["detector_agrees"] == 3


def test_chat_view_reads_every_law_and_the_threshold() -> None:
    gold = {(LAW, "90")}
    results = [
        (chunk(OLD, "33"), 0.30),
        (chunk(OLD, "34"), 0.32),
        (chunk(LAW, "1"), 0.35),
        (chunk(LAW, "90"), 0.36),
    ]
    # Law 12/2003 fills the chat's top 3, so gold at rank 4 is not read.
    view = chat_view(results, gold, top_k=3, min_score=0.4, max_distance=None)
    assert (view["refused"], view["rank"]) == (False, None)
    assert view["best_score"] == 0.7
    assert (
        chat_view(results, gold, top_k=4, min_score=0.4, max_distance=None)["rank"] == 4
    )


def test_chat_view_refuses_below_min_score_and_cuts_far_chunks() -> None:
    gold = {(LAW, "90")}
    near = [(chunk(LAW, "1"), 0.2), (chunk(LAW, "90"), 0.5)]
    refused = chat_view(near, gold, top_k=3, min_score=0.9, max_distance=None)
    assert (refused["refused"], refused["rank"]) == (True, None)
    cut = chat_view(near, gold, top_k=3, min_score=0.4, max_distance=0.3)
    assert cut["found"] == [f"{LAW}|1"] and cut["rank"] is None


# --- second review (#580) ---------------------------------------------------


def test_chat_view_refuses_when_the_distance_cut_leaves_nothing() -> None:
    """Noura's example: best score 0.45 passes, every chunk is beyond 0.5."""
    gold = {(LAW, "90")}
    far = [(chunk(LAW, "90"), 0.55), (chunk(LAW, "1"), 0.6), (chunk(LAW, "2"), 0.7)]
    view = chat_view(far, gold, top_k=3, min_score=0.4, max_distance=0.5)
    assert (view["refused"], view["rank"], view["found"]) == (True, None, [])


def test_chat_view_skips_a_missing_distance_with_a_max_distance() -> None:
    gold = {(LAW, "90")}
    rows = [(chunk(LAW, "1"), None), (chunk(LAW, "90"), 0.3)]
    view = chat_view(rows, gold, top_k=3, min_score=0.4, max_distance=0.5)
    assert view["found"] == [f"{LAW}|90"] and view["rank"] == 1


def test_fallback_reason_only_for_the_joined_query() -> None:
    assert fallback_reason("model", "rejected") is None
    assert fallback_reason("standalone", None) is None
    assert fallback_reason("joined", "timeout") == "timeout"
    assert fallback_reason("joined", "rejected") == "rejected"


class _Slow:
    async def agenerate(self, *args, **kwargs):
        await asyncio.sleep(10)


class _Fails:
    async def agenerate(self, *args, **kwargs):
        raise ConnectionError("down")


class _Answers:
    async def agenerate(self, *args, **kwargs):
        return SimpleNamespace(content="نص")


@pytest.mark.anyio
async def test_reason_recorder_tells_timeout_error_and_answer_apart() -> None:
    slow = ReasonRecorder(_Slow())
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(slow.agenerate(), timeout=0.01)
    assert slow.outcome == "timeout"

    fails = ReasonRecorder(_Fails())
    with pytest.raises(ConnectionError):
        await fails.agenerate()
    assert fails.outcome == "error:ConnectionError"

    answers = ReasonRecorder(_Answers())
    await answers.agenerate()
    assert answers.outcome == "rejected"  # kept only if the rewrite fell back


# --- third review (#580) ----------------------------------------------------


def _settings(key: str | None, base: str = "http://localhost:11434") -> SimpleNamespace:
    secret = SimpleNamespace(get_secret_value=lambda: key) if key else None
    return SimpleNamespace(llm_api_key=secret, llm_api_base=base)


def test_the_api_key_goes_only_to_the_apps_own_model() -> None:
    settings = _settings("k", "https://models.example/v1")
    assert provider_key("https://models.example/v1/", settings) == "k"
    assert provider_key("http://localhost:11434", settings) is None
    assert provider_key("https://models.example/v1", _settings(None)) is None


def _report(cases: int, failed: int) -> dict:
    return {
        "summary": {"failed": failed},
        "cases": [{"id": f"FU-{i}"} for i in range(cases)],
    }


def test_nothing_scored_keeps_the_old_results(tmp_path) -> None:
    out = tmp_path / "followup.json"
    out.write_text("old", encoding="utf-8")
    assert write_report(_report(0, 22), out) == 1
    assert out.read_text(encoding="utf-8") == "old"


def test_a_partial_run_goes_to_its_own_file(tmp_path) -> None:
    out = tmp_path / "followup.json"
    out.write_text("good", encoding="utf-8")
    assert write_report(_report(21, 1), out) == 1
    assert out.read_text(encoding="utf-8") == "good"
    partial = tmp_path / "followup.partial.json"
    assert '"failed": 1' in partial.read_text(encoding="utf-8")
    assert write_report(_report(22, 0), out) == 0
    assert '"failed": 0' in out.read_text(encoding="utf-8")


class _SlowModel:
    """A call that a timeout can't stop, like one in asyncio.to_thread."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.finished = False

    async def agenerate(self, *args, **kwargs):
        await asyncio.sleep(self.seconds)
        self.finished = True
        return SimpleNamespace(content="x")


@pytest.mark.anyio
async def test_a_timed_out_call_is_finished_before_the_next_case() -> None:
    model = _SlowModel(0.3)
    recorder = ReasonRecorder(model)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(recorder.agenerate([]), timeout=0.05)
    assert recorder.outcome == "timeout"
    assert not model.finished  # the timeout didn't stop it
    took = await recorder.finish_abandoned()
    assert model.finished
    assert took is not None and took >= 0.25


@pytest.mark.anyio
async def test_nothing_to_finish_after_a_call_in_time() -> None:
    recorder = ReasonRecorder(_SlowModel(0.0))
    await asyncio.wait_for(recorder.agenerate([]), timeout=1)
    assert await recorder.finish_abandoned() is None


def test_model_errors_count_as_failed_but_timeouts_do_not() -> None:
    records = [
        {"id": "FU-01", "fallback_reason": "timeout"},
        {"id": "FU-02", "fallback_reason": "error:ProviderRateLimitedError"},
        {"id": "FU-03", "fallback_reason": "rejected"},
        {"id": "FU-04", "fallback_reason": None},
        {"id": "FU-05", "fallback_reason": "error:ProviderUnavailableError"},
        {"id": "FU-06", "fallback_reason": "timeout", "abandoned_error": "error:X"},
        {
            "id": "FU-07",
            "fallback_reason": "timeout",
            "abandoned_error": "http_timeout",
        },
    ]
    assert model_errors(records) == ["FU-02", "FU-05", "FU-06"]


class _SlowThenBroken(_SlowModel):
    """Passes the rewrite limit, then fails (e.g. Ollama out of memory: 500)."""

    def __init__(self, seconds: float, error: Exception) -> None:
        super().__init__(seconds)
        self.error = error

    async def agenerate(self, *args, **kwargs):
        await asyncio.sleep(self.seconds)
        raise self.error


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "label"),
    [
        (ProviderUnavailableError("500"), "error:ProviderUnavailableError"),
        (ProviderTimeoutError("120 s"), "http_timeout"),
    ],
)
async def test_a_late_error_after_a_timeout_is_kept(error, label) -> None:
    recorder = ReasonRecorder(_SlowThenBroken(0.2, error))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(recorder.agenerate([]), timeout=0.05)
    assert await recorder.finish_abandoned() is not None
    assert recorder.outcome == "timeout"  # the chat would have timed out too
    assert recorder.abandoned_error == label
    record = {"id": "FU-01", "fallback_reason": "timeout", "abandoned_error": label}
    assert model_errors([record]) == ([] if label == "http_timeout" else ["FU-01"])


class _RecordingSession:
    def __init__(self) -> None:
        self.statements = []

    def execute(self, statement):
        self.statements.append(statement)
        return []


def test_law_14_is_filtered_in_sql_and_searched_exactly() -> None:
    from sqlalchemy.dialects import postgresql

    session = _RecordingSession()
    assert law_search(session, [0.0] * 1024) == []
    first, query = session.statements
    assert str(first) == "SET LOCAL enable_indexscan = off"
    sql = str(query.compile(dialect=postgresql.dialect()))
    assert "legal_chunks.source_name IN" in sql
    assert "LIMIT" in sql


def test_a_partly_loaded_law_is_caught_before_scoring() -> None:
    cases = [
        {"gold": [{"part": "code", "article": 88}]},
        {
            "gold": [
                {"part": "promulgation", "article": 2},
                {"part": "code", "article": 5},
            ]
        },
    ]
    loaded = [(LAW, "88"), (LAW, "5")]
    assert missing_gold(cases, loaded) == [(LAW + ISSUING_SUFFIX, "2")]
    assert missing_gold(cases, [*loaded, (LAW + ISSUING_SUFFIX, 2)]) == []
