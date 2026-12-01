"""Load the legal corpus into the vector store (SCRUM-460).

Run from backend/, with .env loaded and Ollama running:

    uv run python -m scripts.load_corpus                # data/labor_law.jsonl
    uv run python -m scripts.load_corpus path/to/law.jsonl

Each JSONL line: {"id", "source_name", "article_number", "heading", "text"}
(the format written by scripts/embedding_eval/parse_law.py).

Safe to re-run: an article already stored (same source and article number)
is skipped, so only new articles are embedded. The original text is stored
for display; only the embedding uses the normalized text.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from services.rag.embedder import (
    DEFAULT_API_BASE,
    DEFAULT_EMBEDDING_MODEL,
    OllamaEmbedder,
)
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.db.models import LegalChunk
from app.db.vector_store import add_legal_chunk

DEFAULT_CORPUS = Path(__file__).resolve().parents[1] / "data" / "labor_law.jsonl"

# Display names (Arabic) for the source names written by the parser.
SOURCE_NAMES_AR = {
    "Egyptian Labor Law 12-2003": "قانون العمل رقم 12 لسنة 2003",
    "Egyptian Labor Law 12-2003 (مواد الإصدار)": (
        "قانون العمل رقم 12 لسنة 2003 (مواد الإصدار)"
    ),
}


@dataclass(frozen=True)
class Article:
    source_name: str
    article_number: str | None
    text: str


def read_corpus(path: Path) -> list[Article]:
    """Articles from a JSONL file; blank lines and empty texts are skipped."""
    articles: list[Article] = []
    with path.open(encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_no}: not valid JSON") from exc
            text = str(record.get("text") or "").strip()
            if not text:
                continue
            name = str(record.get("source_name") or "").strip()
            number = str(record.get("article_number") or "").strip() or None
            articles.append(Article(SOURCE_NAMES_AR.get(name, name), number, text))
    return articles


def load(session: Session, articles: list[Article], embedder: OllamaEmbedder) -> int:
    """Embed and store articles not already in the database; returns how many."""
    existing = {
        (name, number)
        for name, number in session.execute(
            select(LegalChunk.source_name, LegalChunk.article_number)
        )
    }
    new = [a for a in articles if (a.source_name, a.article_number) not in existing]
    if not new:
        return 0
    vectors = embedder.embed_passages([a.text for a in new])
    for article, vector in zip(new, vectors, strict=True):
        add_legal_chunk(
            session,
            LegalChunk(
                source_type="law",
                source_name=article.source_name,
                article_number=article.article_number,
                text=article.text,
            ),
            vector,
        )
    session.commit()
    return len(new)


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_CORPUS
    embedder = OllamaEmbedder(
        model=os.environ.get("EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL),
        api_base=os.environ.get("EMBEDDING_API_BASE")
        or os.environ.get("LLM_API_BASE")
        or DEFAULT_API_BASE,
        timeout=300.0,
    )
    articles = read_corpus(path)
    url = os.environ["DATABASE_URL"].replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    engine = create_engine(url)
    with Session(engine) as session:
        added = load(session, articles, embedder)
    print(f"Corpus loaded: {added} new articles ({len(articles)} in {path.name}).")


if __name__ == "__main__":
    main()
