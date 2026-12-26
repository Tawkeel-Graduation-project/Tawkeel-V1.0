"""SCRUM-510: retrieval questions for the Consumer Protection and Personal Data
laws, and the chat view of a run with several laws loaded.

None of the questions is lawyer-checked yet.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.eval_retrieval import chat_view, evaluate_retrieval
from scripts.load_corpus import read_corpus

DATA = Path(__file__).resolve().parents[1] / "data"
QUESTIONS = DATA / "eval" / "retrieval_eval_set_consumer_personal.jsonl"
LAWS = {
    "قانون حماية المستهلك رقم 181 لسنة 2018": DATA / "laws" / "consumer-181-2018.jsonl",
    "قانون حماية البيانات الشخصية رقم 151 لسنة 2020": (
        DATA / "laws" / "personal-data-151-2020.jsonl"
    ),
}
CONSUMER, PERSONAL = LAWS
LABOUR = "قانون العمل رقم 14 لسنة 2025"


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


def test_every_gold_article_exists_in_its_law() -> None:
    stored = {
        law: {a.article_number for a in read_corpus(path) if a.source_name == law}
        for law, path in LAWS.items()
    }
    questions = load(QUESTIONS)
    assert len(questions) == 23
    for q in questions:
        assert q["law"] in LAWS, q["id"]
        assert set(q["relevant_articles"]) <= stored[q["law"]], q["id"]
        assert q["lawyer_verified"] is False


def test_ids_are_unique_and_name_their_law() -> None:
    questions = load(QUESTIONS)
    ids = [q["id"] for q in questions]
    assert len(set(ids)) == len(ids)
    for q in questions:
        prefix = "ret-c" if q["law"] == CONSUMER else "ret-p"
        assert q["id"].startswith(prefix), q["id"]


def test_chat_view_counts_another_laws_chunks() -> None:
    results = [
        (chunk(LABOUR, "17"), 0.30),
        (chunk(CONSUMER, "21"), 0.35),
        (chunk(CONSUMER, "17"), 0.40),
    ]
    view = chat_view(results, ["21"], CONSUMER, top_k=3, min_score=0.4)
    assert view["hit"] is True
    assert view["other_law_sources"] == 1
    assert view["best_score"] == pytest.approx(0.7)
    # Labour article 17 is not consumer article 17.
    assert chat_view(results[:1], ["17"], CONSUMER, 3, 0.4)["hit"] is False


def test_chat_view_refuses_below_the_minimum_score() -> None:
    results = [(chunk(CONSUMER, "21"), 0.65)]
    view = chat_view(results, ["21"], CONSUMER, top_k=3, min_score=0.4)
    assert (view["refused"], view["hit"]) == (True, False)


def test_chat_view_drops_sources_beyond_the_max_distance() -> None:
    # Noura's example: the right article is third at distance 0.55.
    results = [
        (chunk(CONSUMER, "5"), 0.30),
        (chunk(CONSUMER, "6"), 0.40),
        (chunk(CONSUMER, "21"), 0.55),
    ]
    assert chat_view(results, ["21"], CONSUMER, 3, 0.4)["hit"] is True
    view = chat_view(results, ["21"], CONSUMER, 3, 0.4, max_distance=0.5)
    assert view["hit"] is False and view["refused"] is False
    assert len(view["sources"]) == 2


def test_chat_view_ignores_bad_distances_like_the_chain() -> None:
    """Noura's example: pgvector gives NaN for an all-zero embedding."""
    results = [(chunk(CONSUMER, "21"), float("nan")), (chunk(CONSUMER, "5"), 0.7)]
    view = chat_view(results, ["21"], CONSUMER, 3, 0.4)
    assert view["best_score"] == pytest.approx(0.3)
    assert (view["refused"], view["hit"]) == (True, False)
    only_bad = [(chunk(CONSUMER, "21"), float("inf")), (chunk(CONSUMER, "5"), "x")]
    view = chat_view(only_bad, ["21"], CONSUMER, 3, 0.4)
    assert (view["best_score"], view["refused"]) == (None, True)
    json.dumps(view, allow_nan=False)  # valid JSON


@pytest.mark.anyio
async def test_chat_view_is_reported_only_when_asked() -> None:
    question = {
        "id": "ret-c01",
        "question": "س",
        "law": CONSUMER,
        "relevant_articles": ["21"],
    }
    results = [
        (chunk(LABOUR, "1"), 0.2),
        (chunk(LABOUR, "2"), 0.2),
        (chunk(LABOUR, "3"), 0.2),
        (chunk(CONSUMER, "21"), 0.3),
    ]
    plain = await evaluate_retrieval([question], FixedRetriever(results))
    assert "chat" not in plain and plain["hit_at_1"] == 1.0

    report = await evaluate_retrieval(
        [question], FixedRetriever(results), chat_top_k=3, chat_min_score=0.4
    )
    # Its own law's article is first among consumer chunks, but the chat's
    # three places all go to labour law.
    assert report["hit_at_1"] == 1.0
    assert report["chat"]["hit"] == 0.0
    assert report["chat"]["questions_with_other_law_sources"] == 1
