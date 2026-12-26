"""Load the legal corpus into the vector store (SCRUM-460, SCRUM-508).

Run from backend/, with .env loaded and Ollama running:

    uv run python -m scripts.load_corpus                # Labour Law 14/2025
    uv run python -m scripts.load_corpus path/to/law.jsonl
    uv run python -m scripts.load_corpus --keep-repealed  # keep Law 12/2003

Two JSONL formats are read:

- {"id", "source_name", "article_number", "heading", "text"}, written by
  scripts/embedding_eval/parse_law.py (data/labor_law.jsonl, Law 12/2003);
- the Official Gazette records in data/laws/ (SCRUM-582), recognised by their
  "law_number" and "part" fields: see ``gazette_article``.

Safe to re-run: an article already stored (same source and article number)
is skipped, so only new articles are embedded. The original text is stored
for display; only the embedding uses the normalized text.

A law that repeals an older one (``REPEALED_BY``) replaces it: once every
article of the new law's full text (``FULL_TEXT``, not just the file loaded)
is stored, the old law's articles, issuing articles included, are deleted, so
the chat can no longer cite a repealed law. If any article is missing, or the
new law has no full text listed, nothing is deleted. ``--keep-repealed``
skips this.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

# Run as a script, Python only sees backend/: add the repository root so that
# ``services`` imports (as the eval scripts do).
BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
for _path in (REPO_ROOT, BACKEND_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from services.rag.embedder import (  # noqa: E402
    DEFAULT_API_BASE,
    DEFAULT_EMBEDDING_MODEL,
    OllamaEmbedder,
)
from sqlalchemy import create_engine, delete, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import LegalChunk  # noqa: E402
from app.db.vector_store import add_legal_chunk  # noqa: E402

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
DEFAULT_CORPUS = DATA_DIR / "laws" / "labor-14-2025.jsonl"

# Display names (Arabic) for the source names written by the parser.
SOURCE_NAMES_AR = {
    "Egyptian Labor Law 12-2003": "قانون العمل رقم 12 لسنة 2003",
    "Egyptian Labor Law 12-2003 (مواد الإصدار)": (
        "قانون العمل رقم 12 لسنة 2003 (مواد الإصدار)"
    ),
}


# Shown after the law's name for its issuing articles (مواد الإصدار), so they
# never share a source with the law's own articles, which are numbered too.
ISSUING_SUFFIX = " (مواد الإصدار)"

# New law -> the laws it repealed. Issuing article 12 of Labour Law 14/2025:
# «يُلغى القانون رقم ١٢ لسنة ٢٠٠٣ بإصدار قانون العمل».
REPEALED_BY = {
    "قانون العمل رقم 14 لسنة 2025": ("قانون العمل رقم 12 لسنة 2003",),
}

# New law -> its full text. The repealed law is deleted only once all of it is
# stored: a part of the law (a test file, a subset) never retires the old one.
FULL_TEXT = {
    "قانون العمل رقم 14 لسنة 2025": DEFAULT_CORPUS,
}

# The heading line a Gazette record starts with: «مادة (١) :» or «( المادة الأولى )».
_ARTICLE_HEADING_RE = re.compile(
    r"^(?:مادة\s*\(\s*[0-9٠-٩]+\s*\)\s*:?|\(\s*المادة\s+[\u0621-\u064a ]+\))$"
)


@dataclass(frozen=True)
class Article:
    source_name: str
    article_number: str | None
    text: str


def gazette_article(record: dict) -> Article:
    """One Official Gazette record from data/laws/ as an Article (SCRUM-582).

    The source is the law's Arabic name and number («قانون العمل رقم 14 لسنة
    2025»), with «(مواد الإصدار)» added for issuing articles. The heading line is
    dropped: the article number is stored apart, as for Law 12/2003.
    """
    number, year = str(record["law_number"]).split("/")
    source = f"{record['law_name_ar']} رقم {number} لسنة {year}"
    if record["part"] == "promulgation":
        source += ISSUING_SUFFIX
    elif record["part"] != "code":
        raise ValueError(f"{record.get('id')}: unknown part {record['part']!r}")
    first, _, rest = str(record.get("text") or "").strip().partition("\n")
    text = rest if _ARTICLE_HEADING_RE.match(first.strip()) else f"{first}\n{rest}"
    return Article(source, str(record["article_id"]), text.strip())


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
            if "law_number" in record and "part" in record:
                article = gazette_article(record)
                if article.text:
                    articles.append(article)
                continue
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


def repealed_sources(articles: list[Article]) -> list[str]:
    """Source names of the laws these articles repeal, issuing articles included."""
    laws = {a.source_name.removesuffix(ISSUING_SUFFIX) for a in articles}
    old = sorted({name for law in laws for name in REPEALED_BY.get(law, ())})
    return [source for name in old for source in (name, name + ISSUING_SUFFIX)]


def full_text_of(articles: list[Article]) -> list[Article]:
    """Every article of the repealing laws in ``articles``, from ``FULL_TEXT``."""
    laws = {a.source_name.removesuffix(ISSUING_SUFFIX) for a in articles}
    full: list[Article] = []
    for law in sorted(laws & REPEALED_BY.keys()):
        if law not in FULL_TEXT:
            raise RuntimeError(
                f"No full text listed for {law}; the repealed law was kept."
            )
        sources = (law, law + ISSUING_SUFFIX)
        full += [a for a in read_corpus(FULL_TEXT[law]) if a.source_name in sources]
    return full


def retire_repealed(
    session: Session,
    articles: list[Article],
    full_text: list[Article] | None = None,
) -> int:
    """Delete the articles of the laws ``articles`` repeal; returns how many.

    Nothing is deleted unless every article of the new law's full text
    (``full_text``, by default from ``FULL_TEXT``) is stored, so the chat is
    never left with only part of the law in force.
    """
    old = repealed_sources(articles)
    if not old:
        return 0
    required = full_text_of(articles) if full_text is None else full_text
    # Search skips rows without an embedding, so those don't count as stored.
    stored = {
        (name, number)
        for name, number in session.execute(
            select(LegalChunk.source_name, LegalChunk.article_number).where(
                LegalChunk.embedding.is_not(None)
            )
        )
    }
    missing = [a for a in required if (a.source_name, a.article_number) not in stored]
    if missing:
        raise RuntimeError(
            f"{len(missing)} articles of the new law are not stored; "
            "the repealed law was kept."
        )
    result = session.execute(delete(LegalChunk).where(LegalChunk.source_name.in_(old)))
    session.commit()
    return result.rowcount or 0


def retire_or_warn(session: Session, articles: list[Article]) -> tuple[int, str | None]:
    """``retire_repealed``, but a law that can't be retired yet is a warning.

    The new articles are already stored by then, so the load itself worked.
    Reading the full text can also fail (missing file, bad JSON, bad line):
    then nothing is deleted either.
    """
    try:
        return retire_repealed(session, articles), None
    except RuntimeError as exc:
        return 0, str(exc)
    except (OSError, ValueError, KeyError) as exc:
        return 0, (
            f"the new law's full text could not be read "
            f"({type(exc).__name__}: {exc}); the repealed law was kept."
        )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Load a law into legal_chunks.")
    parser.add_argument("path", nargs="?", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument(
        "--keep-repealed",
        action="store_true",
        help="do not delete the articles of laws this one repeals",
    )
    args = parser.parse_args(argv)
    path = args.path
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
        retired, not_retired = (
            (0, None) if args.keep_repealed else retire_or_warn(session, articles)
        )
    print(f"Corpus loaded: {added} new articles ({len(articles)} in {path.name}).")
    if not_retired:
        print(f"Warning: nothing was deleted. {not_retired}")
    if retired:
        old = ", ".join(repealed_sources(articles))
        print(f"Repealed law removed: {retired} articles ({old}).")
    repealed = {
        s
        for law in REPEALED_BY.values()
        for name in law
        for s in (name, name + ISSUING_SUFFIX)
    }
    if any(a.source_name in repealed for a in articles):
        print("Warning: this file is a repealed law; the chat may cite it.")


if __name__ == "__main__":
    main()
