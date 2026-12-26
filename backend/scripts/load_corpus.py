"""Load the legal corpus into the vector store (SCRUM-460, SCRUM-508).

Run from backend/, with .env loaded and the embedding model reachable (Ollama,
or OpenAI with EMBEDDING_PROVIDER=openai and OPENAI_API_KEY):

    uv run python -m scripts.load_corpus                # Labour Law 14/2025
    uv run python -m scripts.load_corpus path/to/law.jsonl
    uv run python -m scripts.load_corpus --keep-repealed  # don't remove Law 12/2003
    uv run python -m scripts.load_corpus data/labor_law.jsonl --keep-repealed  # 12/2003
    uv run python -m scripts.load_corpus data/laws/labor-14-2025.jsonl --replace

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
skips this. A repealed law itself is loaded only with ``--keep-repealed``.

An article counts as stored only if it has an embedding (search skips the
rest): a row without one is embedded again by the next load.

``--replace`` is for a new embedding model, whose vectors can't be compared with
the old ones: it re-embeds the given files and removes every other law article,
in one transaction. Restart the backend with the same embedding settings after.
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

from services.llm.providers.openai import DEFAULT_OPENAI_API_BASE  # noqa: E402
from services.rag.embedder import (  # noqa: E402
    DEFAULT_API_BASE,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_OPENAI_EMBEDDING_MODEL,
    Embedder,
    OllamaEmbedder,
    OpenAIEmbedder,
)
from sqlalchemy import create_engine, delete, select  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.models import LegalChunk  # noqa: E402
from app.db.vector_store import add_legal_chunk  # noqa: E402

LAW = "law"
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


def _store(
    session: Session, articles: list[Article], vectors: list[list[float]]
) -> None:
    for article, vector in zip(articles, vectors, strict=True):
        add_legal_chunk(
            session,
            LegalChunk(
                source_type=LAW,
                source_name=article.source_name,
                article_number=article.article_number,
                text=article.text,
            ),
            vector,
        )


def stored_articles(session: Session) -> set[tuple[str, str | None]]:
    """(source, article number) of the rows search can find: with an embedding.

    ``load`` and ``retire_repealed`` both use this, so an article without an
    embedding is embedded again by the next load instead of blocking the
    retirement for good.
    """
    return {
        (name, number)
        for name, number in session.execute(
            select(LegalChunk.source_name, LegalChunk.article_number).where(
                LegalChunk.embedding.is_not(None)
            )
        )
    }


def load(session: Session, articles: list[Article], embedder: Embedder) -> int:
    """Embed and store articles not already stored; returns how many."""
    stored = stored_articles(session)
    new = [a for a in articles if (a.source_name, a.article_number) not in stored]
    if not new:
        return 0
    vectors = embedder.embed_passages([a.text for a in new])
    # Rows of these articles without an embedding are replaced, not duplicated.
    for article in new:
        session.execute(
            delete(LegalChunk).where(
                LegalChunk.embedding.is_(None),
                LegalChunk.source_name == article.source_name,
                LegalChunk.article_number == article.article_number,
            )
        )
    _store(session, new, vectors)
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
    stored = stored_articles(session)
    missing = [a for a in required if (a.source_name, a.article_number) not in stored]
    if missing:
        raise RuntimeError(
            f"{len(missing)} articles of the new law are not stored; "
            "the repealed law was kept."
        )
    result = session.execute(delete(LegalChunk).where(LegalChunk.source_name.in_(old)))
    session.commit()
    return result.rowcount or 0


def repealed_laws_in(articles: list[Article]) -> list[str]:
    """Source names among ``articles`` that a later law repealed."""
    repealed = {
        source
        for laws in REPEALED_BY.values()
        for name in laws
        for source in (name, name + ISSUING_SUFFIX)
    }
    return sorted({a.source_name for a in articles} & repealed)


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


def replace(session: Session, articles: list[Article], embedder: Embedder) -> int:
    """Swap every stored law article for ``articles``; returns how many went.

    Everything is embedded before the database is touched, and the swap is one
    transaction: the chat sees the old articles or the new ones, never a mix,
    and a failure leaves the old ones in place.
    """
    if not articles:
        raise ValueError("no articles to load; nothing was replaced")
    vectors = embedder.embed_passages([a.text for a in articles])
    with session.begin():
        removed = session.execute(
            delete(LegalChunk).where(LegalChunk.source_type == LAW)
        ).rowcount
        _store(session, articles, vectors)
    return removed


def embedder_from_env() -> Embedder:
    """Same variables as the app, from the shell only (``.env`` is not read)."""
    env = os.environ.get
    if env("EMBEDDING_PROVIDER", "").strip().lower() == "openai":
        # Only published law text is sent, so no redaction filter is needed.
        return OpenAIEmbedder(
            api_key=env("OPENAI_API_KEY"),
            model=env("OPENAI_EMBEDDING_MODEL") or DEFAULT_OPENAI_EMBEDDING_MODEL,
            api_base=env("OPENAI_API_BASE") or DEFAULT_OPENAI_API_BASE,
            timeout=120.0,
            total_deadline=300.0,
            max_attempts=5,
            retry_backoff=2.0,
        )
    return OllamaEmbedder(
        model=env("EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL),
        api_base=env("EMBEDDING_API_BASE") or env("LLM_API_BASE") or DEFAULT_API_BASE,
        timeout=300.0,
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m scripts.load_corpus")
    parser.add_argument("paths", nargs="*", type=Path, metavar="law.jsonl")
    parser.add_argument(
        "--replace",
        action="store_true",
        help="re-embed these files and remove every other stored law article",
    )
    parser.add_argument(
        "--keep-repealed",
        action="store_true",
        help=(
            "don't remove laws these files repeal; needed to load a repealed law. "
            "With --replace, a repealed law stays only if its file is listed too"
        ),
    )
    args = parser.parse_args(argv)
    if args.replace and not args.paths:
        parser.error("--replace needs the law files to keep")

    paths = args.paths or [DEFAULT_CORPUS]
    articles = [article for path in paths for article in read_corpus(path)]
    repealed = repealed_laws_in(articles)
    if repealed and not args.keep_repealed:
        parser.error(
            f"{', '.join(repealed)} was repealed; the chat would cite it. "
            "Pass --keep-repealed to load it anyway."
        )
    names = ", ".join(path.name for path in paths)
    embedder = embedder_from_env()
    url = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg")
    print(
        f"Database: {url.host}/{url.database}. Embeddings: {embedder.model}",
        flush=True,  # shown before the slow part, not after it
    )
    with Session(create_engine(url)) as session:
        if args.replace:
            removed = replace(session, articles, embedder)
            print(
                f"Corpus replaced: {removed} articles removed, "
                f"{len(articles)} stored from {names}."
            )
            return
        added = load(session, articles, embedder)
        retired, not_retired = (
            (0, None) if args.keep_repealed else retire_or_warn(session, articles)
        )
    print(f"Corpus loaded: {added} new articles ({len(articles)} in {names}).")
    if not_retired:
        print(f"Warning: nothing was deleted. {not_retired}")
    if retired:
        old = ", ".join(repealed_sources(articles))
        print(f"Repealed law removed: {retired} articles ({old}).")
    if added < len(articles):
        print("Stored articles keep their old vectors; new model? Use --replace.")


if __name__ == "__main__":
    main()
