"""Measure retrieval confidence to calibrate RETRIEVAL_MIN_SCORE (SCRUM-326).

Embeds each question and finds its closest articles, exactly as the chat does,
without calling the language model, so it takes a few seconds. Prints the
confidence (cosine similarity of the closest article) of questions the labor
law answers ("in") and of questions it doesn't ("out"), and suggests a
threshold between the two groups.

Run from backend/ with the embedding model and the database up:

    uv run python -m scripts.measure_retrieval
    uv run python -m scripts.measure_retrieval "سؤال" "سؤال تاني"

With questions on the command line, only those are measured (labelled "ask").
"""

from __future__ import annotations

import asyncio
import statistics
import sys

from services.llm.outbound import register_outbound_filter
from services.llm.redaction.outbound_filter import build_default_outbound_filter
from services.llm.redaction.store import InMemoryPlaceholderStore
from services.rag.embedder import build_embedder, uses_openai_embeddings
from services.rag.retrieval import PgVectorRetriever
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import get_settings

# (label, question): "in" = answered by the labour law (12/2003 and 14/2025),
# "out" = not.
QUESTIONS: list[tuple[str, str]] = [
    ("in", "ليا كام يوم إجازة في السنة؟"),
    ("in", "صاحب الشغل لازم يبلغني قبل ما يفصلني بقد إيه؟"),
    ("in", "ساعات الشغل في اليوم المفروض تبقى كام ساعة؟"),
    ("in", "الست الحامل ليها إجازة وضع كام يوم؟"),
    ("in", "فترة الاختبار في الشغل ممكن تطول قد إيه؟"),
    ("in", "لو اشتغلت ساعات زيادة ليا أجر إضافي؟"),
    ("in", "ليا حق في يوم راحة في الأسبوع؟"),
    ("in", "لو عيّنت ليا إجازة مرضية بمرتب؟"),
    ("in", "ينفع صاحب الشغل يخصم من مرتبي؟"),
    ("in", "صاحب الشغل فصلني من غير سبب، أعمل إيه؟"),
    ("out", "جوزي طلقني، الحضانة بتبقى لمين؟"),
    ("out", "صاحب الشقة عايز يطردني قبل ما العقد يخلص"),
    ("out", "أبويا مات، الورث بيتقسم إزاي؟"),
    ("out", "خدت مخالفة مرور غلط، أعمل تظلم إزاي؟"),
    ("out", "حد كتبلي شيك من غير رصيد"),
    ("out", "إزاي أعمل كيكة شوكولاتة؟"),
    ("out", "الجو هيبقى عامل إيه بكرة؟"),
    ("out", "حد سرق موبايلي في المترو"),
    ("out", "عايز أفتح شركة، محتاج ورق إيه؟"),
    ("out", "جاري عامل دوشة كل يوم بالليل"),
]


async def measure(questions: list[tuple[str, str]]) -> None:
    settings = get_settings()
    if uses_openai_embeddings(settings):
        # The app's redaction, with the placeholders kept in memory only.
        register_outbound_filter(
            build_default_outbound_filter(store=InMemoryPlaceholderStore())
        )
    embedder = build_embedder(settings)
    engine = create_engine(settings.sqlalchemy_database_url)
    scores: dict[str, list[float]] = {"in": [], "out": [], "ask": []}
    with Session(engine) as db:
        retriever = PgVectorRetriever(db)
        for label, question in questions:
            embedding = await embedder.embed_query(question)
            results = await retriever.retrieve(embedding, limit=settings.rag_chat_top_k)
            best = 1.0 - min(distance for _chunk, distance in results)
            articles = ", ".join(str(c.article_number) for c, _d in results)
            scores[label].append(best)
            print(f"{label:<4} {best:.4f}  [{articles}]  {question}")

    if not scores["in"] or not scores["out"]:
        print(f"current RETRIEVAL_MIN_SCORE: {settings.retrieval_min_score}")
        return
    lowest_in, highest_out = min(scores["in"]), max(scores["out"])
    print()
    print(f"in:  min {lowest_in:.4f}  median {statistics.median(scores['in']):.3f}")
    print(f"out: max {highest_out:.4f}  median {statistics.median(scores['out']):.3f}")
    print(f"current RETRIEVAL_MIN_SCORE: {settings.retrieval_min_score}")
    if highest_out < lowest_in:
        print(
            "The groups are separated; suggested RETRIEVAL_MIN_SCORE="
            f"{(highest_out + lowest_in) / 2:.2f}"
        )
    else:
        print(
            "The groups overlap: no threshold separates them all. Send these "
            "numbers to choose one (or improve retrieval first)."
        )


def main() -> None:
    asked = [("ask", q) for q in sys.argv[1:]]
    asyncio.run(measure(asked or QUESTIONS))


if __name__ == "__main__":
    main()
