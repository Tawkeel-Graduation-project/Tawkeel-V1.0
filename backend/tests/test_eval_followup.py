"""SCRUM-574: scoring of follow-up retrieval with and without the rewrite.

The run needs SCRUM-573, Ollama and a database; these tests check the parts
that turn search results into numbers, and that every gold article exists.
"""

from types import SimpleNamespace

from scripts.eval_followup import (
    BACKEND_DIR,
    DEFAULT_SET,
    ISSUING_SUFFIX,
    LAW,
    gold_keys,
    law_articles,
    load_cases,
    rank_of_gold,
    summarize,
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
                q: {"query": followup if q != "joined" else "x", "rank": r}
                for q, r in ranks.items()
            },
        }

    records = [
        record("ellipsis", None, 1, 2),
        record("ellipsis", 4, 2, None, method="joined"),
        record("standalone", 1, 1, 1, method="standalone"),
    ]
    summary = summarize(records)
    assert summary["overall"]["alone"] == {"hit_at_3": 1, "hit_at_5": 2}
    assert summary["overall"]["rewrite"] == {"hit_at_3": 3, "hit_at_5": 3}
    assert summary["by_category"]["ellipsis"]["joined"] == {
        "hit_at_3": 1,
        "hit_at_5": 1,
    }
    assert summary["rewrite_methods"] == {"joined": 1, "model": 1, "standalone": 1}
    assert (summary["standalone_unchanged"], summary["standalone_cases"]) == (1, 1)
    assert summary["detector_agrees"] == 3
