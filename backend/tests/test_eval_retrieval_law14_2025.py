"""SCRUM-583: retrieval questions for Labour Law 14/2025, and scoring that keeps
issuing articles and other laws apart.

The 35 questions are the ones in retrieval_eval_set.jsonl (Law 12/2003), with
the Law 14/2025 articles that answer them. None is lawyer-checked yet.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.eval_retrieval import (
    evaluate_retrieval,
    extract_article_from_chunk,
    normalize_article_number,
)

DATA = Path(__file__).resolve().parents[1] / "data"
NEW_SET = DATA / "eval" / "retrieval_eval_set_law14_2025.jsonl"
OLD_SET = DATA / "eval" / "retrieval_eval_set.jsonl"
LAW_FILE = DATA / "laws" / "labor-14-2025.jsonl"
LAW = "قانون العمل رقم 14 لسنة 2025"
ISSUING = LAW + " (مواد الإصدار)"
OLD_LAW = "قانون العمل رقم 12 لسنة 2003"


def load(path: Path) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def chunk(source: str, number: str) -> SimpleNamespace:
    return SimpleNamespace(source_name=source, article_number=number)


class FixedRetriever:
    def __init__(self, results: list[Any]) -> None:
        self.results = results

    async def retrieve(self, query_or_embedding: Any, *, limit: int) -> list[Any]:
        return self.results[:limit]


# --- the question set ---------------------------------------------------------


def test_scrum_583_same_questions_as_the_2003_set() -> None:
    new, old = load(NEW_SET), load(OLD_SET)
    assert [(q["id"], q["question"]) for q in new] == [
        (q["id"], q["question"]) for q in old
    ]


def test_scrum_583_every_article_exists_in_law_14_2025() -> None:
    records = load(LAW_FILE)
    body = {r["article_id"] for r in records if r["part"] == "code"}
    issuing = {r["article_id"] for r in records if r["part"] == "promulgation"}
    for q in load(NEW_SET):
        assert q["law"] == LAW
        assert q["relevant_articles"], q["id"]
        for article in q["relevant_articles"]:
            if article.startswith("issuing:"):
                assert article.removeprefix("issuing:") in issuing, q["id"]
            else:
                assert article in body, q["id"]


def test_scrum_583_not_lawyer_checked_and_explained() -> None:
    for q in load(NEW_SET):
        assert q["lawyer_verified"] is False
        assert q["notes"].strip()


# --- scoring ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [("issuing:1", "issuing:1"), ("issuing:01", "issuing:1"), ("90", "90")],
)
def test_scrum_583_issuing_prefix_is_kept(value: str, expected: str) -> None:
    assert normalize_article_number(value) == expected


def test_scrum_583_issuing_chunk_is_not_body_article() -> None:
    assert extract_article_from_chunk(chunk(ISSUING, "1"), LAW) == "issuing:1"
    assert extract_article_from_chunk(chunk(LAW, "1"), LAW) == "1"


def test_scrum_583_chunk_from_another_law_never_counts() -> None:
    assert extract_article_from_chunk(chunk(OLD_LAW, "90"), LAW) is None


def test_scrum_583_without_a_law_old_behaviour_is_unchanged() -> None:
    assert extract_article_from_chunk(chunk(OLD_LAW, "33")) == "33"
    assert extract_article_from_chunk({"article_number": "المادة 33"}) == "33"


@pytest.mark.anyio
async def test_scrum_583_end_to_end_scoring() -> None:
    questions = [
        {"id": "a", "question": "س1", "law": LAW, "relevant_articles": ["90"]},
        {"id": "b", "question": "س2", "law": LAW, "relevant_articles": ["issuing:1"]},
    ]
    # Old law article 90 first: dropped, it is another law. Then body
    # article 1, then the right ones.
    retriever = FixedRetriever(
        [chunk(OLD_LAW, "90"), chunk(LAW, "1"), chunk(LAW, "90"), chunk(ISSUING, "1")]
    )
    report = await evaluate_retrieval(questions, retriever)
    first, second = report["per_question"]
    assert first["retrieved_articles"] == ["1", "90", "issuing:1"]
    assert (first["hit_at_1"], first["hit_at_3"]) == (False, True)
    assert second["reciprocal_rank"] == round(1 / 3, 4)


# --- live mode (SCRUM-583) ----------------------------------------------------


class FakeEmbedder:
    async def embed_query(self, text: str) -> list[float]:
        return [0.0]


@pytest.mark.anyio
async def test_scrum_583_live_mode_writes_a_report(tmp_path: Path) -> None:
    from scripts.eval_retrieval import run_live_evaluation

    dataset = tmp_path / "set.jsonl"
    dataset.write_text(
        json.dumps(
            {"id": "a", "question": "س", "law": LAW, "relevant_articles": ["90"]},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "report.json"
    retriever = FixedRetriever([(chunk(LAW, "90"), 0.1)])
    report = await run_live_evaluation(
        dataset, out, False, embedder=FakeEmbedder(), retriever=retriever
    )
    assert report["hit_at_1"] == 1.0
    assert json.loads(out.read_text(encoding="utf-8"))["evaluated_count"] == 1


# --- after review (#545) ------------------------------------------------------


def test_scrum_583_old_set_scoring_ignores_issuing_marks() -> None:
    """Without a law, an issuing chunk still scores as its digits (Law 12/2003)."""
    old_issuing = chunk("قانون العمل رقم 12 لسنة 2003 (مواد الإصدار)", "4")
    assert extract_article_from_chunk(old_issuing) == "4"


def test_scrum_583_plain_values_never_count_for_a_named_law() -> None:
    assert extract_article_from_chunk("90", LAW) is None
    assert extract_article_from_chunk(("90",), LAW) is None
    assert extract_article_from_chunk("90") == "90"


def test_scrum_583_law_names_compare_after_normalising_digits_and_spaces() -> None:
    arabic_digits = chunk("قانون العمل رقم ١٤ لسنة ٢٠٢٥", "90")
    extra_spaces = chunk("قانون العمل  رقم 14 لسنة 2025 ", "90")
    assert extract_article_from_chunk(arabic_digits, LAW) == "90"
    assert extract_article_from_chunk(extra_spaces, LAW) == "90"


def test_scrum_583_a_longer_name_is_another_law() -> None:
    assert extract_article_from_chunk(chunk(LAW + "0", "90"), LAW) is None
    assert extract_article_from_chunk(chunk(LAW + " المعدل", "90"), LAW) is None


# --- live mode guards, after review (#546) ------------------------------------


def test_scrum_583_guard_refuses_a_law_that_is_not_loaded() -> None:
    from scripts.eval_retrieval import missing_laws

    questions = [{"law": LAW}]
    only_2003 = {OLD_LAW: 208}
    assert missing_laws(questions, only_2003) == [LAW]
    loaded = {LAW: 298, ISSUING: 13, OLD_LAW: 208}
    assert missing_laws(questions, loaded) == []
    assert missing_laws(questions, {"قانون العمل رقم ١٤ لسنة ٢٠٢٥": 1}) == []
    assert missing_laws([{}], {OLD_LAW: 1}) == []


def test_scrum_583_output_file_depends_on_the_set() -> None:
    from scripts.eval_retrieval import (
        DEFAULT_EVAL_SET,
        DEFAULT_OUTPUT,
        default_output_for,
    )

    assert default_output_for(DEFAULT_EVAL_SET) == DEFAULT_OUTPUT
    assert default_output_for(NEW_SET).name == "retrieval_law14_2025.json"


@pytest.mark.anyio
async def test_scrum_583_live_mode_needs_both_fakes_or_neither(tmp_path: Path) -> None:
    from scripts.eval_retrieval import run_live_evaluation

    with pytest.raises(ValueError, match="both"):
        await run_live_evaluation(NEW_SET, None, False, retriever=FixedRetriever([]))


@pytest.mark.anyio
async def test_scrum_583_setup_errors_become_one_clear_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.config as config
    from scripts.eval_retrieval import run_live_evaluation

    def broken_settings() -> None:
        raise KeyError("DATABASE_URL")

    monkeypatch.setattr(config, "get_settings", broken_settings)
    with pytest.raises(RuntimeError, match="Live retrieval evaluation failed"):
        await run_live_evaluation(NEW_SET, None, False)


# --- after review (#546) ------------------------------------------------------


def test_scrum_583_a_set_with_no_law_needs_law_12_2003() -> None:
    from scripts.eval_retrieval import missing_laws

    assert missing_laws([{}], {}) == [OLD_LAW]
    # Only Law 14/2025 loaded: the old answers would be compared with it.
    assert missing_laws([{}], {LAW: 298, ISSUING: 13}) == [OLD_LAW]


def test_scrum_583_issuing_articles_alone_do_not_count_as_loaded() -> None:
    from scripts.eval_retrieval import missing_laws

    questions = [{"law": LAW}]
    assert missing_laws(questions, {ISSUING: 13}) == [LAW]
    assert missing_laws(questions, {ISSUING: 13, OLD_LAW: 208}) == [LAW]


@pytest.mark.anyio
async def test_scrum_583_another_law_cannot_push_out_the_right_article() -> None:
    """Five Law 12/2003 chunks first: the 14/2025 article is still scored."""
    questions = [{"id": "a", "question": "س", "law": LAW, "relevant_articles": ["90"]}]
    retriever = FixedRetriever(
        [chunk(OLD_LAW, str(n)) for n in range(5)] + [chunk(LAW, "90")]
    )
    report = await evaluate_retrieval(questions, retriever)
    assert report["per_question"][0]["retrieved_articles"] == ["90"]
    assert report["hit_at_1"] == 1.0


@pytest.mark.anyio
async def test_scrum_583_old_set_scores_law_12_2003_only() -> None:
    questions = [{"id": "a", "question": "س", "relevant_articles": ["33"]}]
    retriever = FixedRetriever(
        [chunk(LAW, "33"), chunk(OLD_LAW, "34"), chunk(OLD_LAW, "33")]
    )
    report = await evaluate_retrieval(questions, retriever)
    assert report["per_question"][0]["retrieved_articles"] == ["34", "33"]
    assert report["per_question"][0]["reciprocal_rank"] == 0.5


@pytest.mark.anyio
async def test_scrum_583_more_chunks_are_fetched_than_scored() -> None:
    from scripts.eval_retrieval import FETCH_FACTOR

    seen: list[int] = []

    class Counting:
        async def retrieve(self, query_or_embedding: Any, *, limit: int) -> list[Any]:
            seen.append(limit)
            return [chunk(LAW, str(n)) for n in range(limit)]

    questions = [{"id": "a", "question": "س", "law": LAW, "relevant_articles": ["1"]}]
    report = await evaluate_retrieval(questions, Counting())
    assert seen == [5 * FETCH_FACTOR]
    assert len(report["per_question"][0]["retrieved_articles"]) == 5


def test_scrum_583_verified_only_has_its_own_output_file() -> None:
    from scripts.eval_retrieval import (
        DEFAULT_EVAL_SET,
        DEFAULT_OUTPUT,
        default_output_for,
    )

    assert default_output_for(NEW_SET, verified_only=True).name == (
        "retrieval_law14_2025_verified.json"
    )
    assert default_output_for(DEFAULT_EVAL_SET, True).name == (
        "retrieval_baseline_verified.json"
    )
    assert default_output_for(DEFAULT_EVAL_SET) == DEFAULT_OUTPUT
