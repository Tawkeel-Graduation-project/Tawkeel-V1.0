"""SCRUM-508: loading Labour Law 14/2025 removes the repealed Law 12/2003.

The old law's articles (and its issuing articles) are deleted only once every
article of the new law's full text is stored, so the chat always has a whole
labour law.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import scripts.load_corpus as load_corpus
from scripts.load_corpus import (
    DEFAULT_CORPUS,
    FULL_TEXT,
    ISSUING_SUFFIX,
    REPEALED_BY,
    Article,
    full_text_of,
    load,
    main,
    read_corpus,
    repealed_laws_in,
    repealed_sources,
    retire_or_warn,
    retire_repealed,
)

NEW = "قانون العمل رقم 14 لسنة 2025"
OLD = "قانون العمل رقم 12 لسنة 2003"
LAWS = Path(__file__).resolve().parents[1] / "data" / "laws"


def new_law() -> list[Article]:
    return [
        Article(NEW + ISSUING_SUFFIX, "12", "يُلغى القانون رقم ١٢ لسنة ٢٠٠٣."),
        Article(NEW, "1", "نص"),
        Article(NEW, "2", "نص"),
    ]


def session_with(stored: list[tuple[str, str]], deleted: int = 0) -> Mock:
    session = Mock()
    session.execute.side_effect = [stored, SimpleNamespace(rowcount=deleted)]
    return session


def test_default_corpus_is_labour_law_2025() -> None:
    assert DEFAULT_CORPUS == LAWS / "labor-14-2025.jsonl"
    sources = {a.source_name for a in read_corpus(DEFAULT_CORPUS)}
    assert sources == {NEW, NEW + ISSUING_SUFFIX}


def test_the_repeal_is_in_the_law_itself() -> None:
    """Issuing article 12 of Law 14/2025 repeals Law 12/2003."""
    issuing_12 = next(
        a
        for a in read_corpus(DEFAULT_CORPUS)
        if a.source_name == NEW + ISSUING_SUFFIX and a.article_number == "12"
    )
    assert "يُلغى القانون رقم ١٢ لسنة ٢٠٠٣" in issuing_12.text
    assert REPEALED_BY[NEW] == (OLD,)


def test_repealed_sources_cover_body_and_issuing_articles() -> None:
    assert repealed_sources(new_law()) == [OLD, OLD + ISSUING_SUFFIX]
    assert repealed_sources([Article(OLD, "1", "نص")]) == []
    assert (
        repealed_sources([Article("قانون حماية المستهلك رقم 181 لسنة 2018", "1", "نص")])
        == []
    )


def test_old_law_is_deleted_once_the_new_one_is_stored() -> None:
    stored = [(a.source_name, a.article_number) for a in new_law()] + [(OLD, "1")]
    session = session_with(stored, deleted=216)
    assert retire_repealed(session, new_law(), full_text=new_law()) == 216
    statement = session.execute.call_args_list[1].args[0]
    sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert sql.startswith("DELETE FROM legal_chunks")
    assert f"'{OLD}'" in sql and f"'{OLD}{ISSUING_SUFFIX}'" in sql
    assert f"'{NEW}'" not in sql
    session.commit.assert_called_once()


def test_nothing_is_deleted_if_a_new_article_is_missing() -> None:
    stored = [(NEW, "1"), (OLD, "1")]  # issuing 12 and body 2 are missing
    session = session_with(stored)
    with pytest.raises(RuntimeError, match="2 articles of the new law are not stored"):
        retire_repealed(session, new_law(), full_text=new_law())
    assert session.execute.call_count == 1  # only the select, no delete
    session.commit.assert_not_called()


def test_a_law_that_repeals_nothing_touches_nothing() -> None:
    session = Mock()
    assert retire_repealed(session, [Article(OLD, "1", "نص")]) == 0
    session.execute.assert_not_called()


# --- after review (#567) ------------------------------------------------------


def stored_pairs(articles: list[Article]) -> list[tuple[str, str | None]]:
    return [(a.source_name, a.article_number) for a in articles]


def test_full_text_of_labour_law_2025_is_all_311_articles() -> None:
    assert FULL_TEXT[NEW] == DEFAULT_CORPUS
    full = full_text_of([Article(NEW, "1", "نص")])
    assert len(full) == 311
    assert sum(a.source_name == NEW + ISSUING_SUFFIX for a in full) == 13


def test_a_part_of_the_new_law_does_not_delete_the_old_one() -> None:
    """Ten articles loaded and stored: the other 301 are missing, so 12/2003 stays."""
    part = read_corpus(DEFAULT_CORPUS)[:10]
    session = session_with(stored_pairs(part) + [(OLD, "1")])
    with pytest.raises(
        RuntimeError, match="301 articles of the new law are not stored"
    ):
        retire_repealed(session, part)
    assert session.execute.call_count == 1  # only the select, no delete
    session.commit.assert_not_called()


def test_the_whole_law_stored_deletes_the_old_one_even_from_a_part() -> None:
    """A later partial load is fine once the whole law is already stored."""
    full = read_corpus(DEFAULT_CORPUS)
    session = session_with(stored_pairs(full) + [(OLD, "1")], deleted=208)
    assert retire_repealed(session, full[:10]) == 208


def test_a_repealing_law_with_no_full_text_listed_keeps_the_old_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(load_corpus, "FULL_TEXT", {})
    session = session_with(stored_pairs(new_law()))
    with pytest.raises(RuntimeError, match="No full text listed"):
        retire_repealed(session, new_law())
    session.execute.assert_not_called()


def test_a_partial_load_warns_instead_of_failing() -> None:
    part = read_corpus(DEFAULT_CORPUS)[:10]
    session = session_with(stored_pairs(part) + [(OLD, "1")])
    retired, warning = retire_or_warn(session, part)
    assert retired == 0
    assert (
        warning is not None and "301 articles of the new law are not stored" in warning
    )
    session.commit.assert_not_called()


def test_an_unreadable_full_text_warns_and_keeps_the_old_law(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Noura's example: the full-text file is missing or has a bad line."""
    session = session_with(stored_pairs(new_law()))
    monkeypatch.setitem(load_corpus.FULL_TEXT, NEW, tmp_path / "missing.jsonl")
    retired, warning = retire_or_warn(session, new_law())
    assert retired == 0 and warning is not None
    assert "FileNotFoundError" in warning and "the repealed law was kept" in warning

    bad = tmp_path / "bad.jsonl"
    bad.write_text("{not json\n", encoding="utf-8")
    monkeypatch.setitem(load_corpus.FULL_TEXT, NEW, bad)
    retired, warning = retire_or_warn(session, new_law())
    assert retired == 0 and warning is not None and "not valid JSON" in warning
    session.execute.assert_not_called()
    session.commit.assert_not_called()


def test_only_rows_with_an_embedding_count_as_stored() -> None:
    session = session_with(stored_pairs(new_law()), deleted=1)
    retire_repealed(session, new_law(), full_text=new_law())
    select_sql = str(session.execute.call_args_list[0].args[0])
    assert "legal_chunks.embedding IS NOT NULL" in select_sql


# --- second review (#567) ---------------------------------------------------


class _Embedder:
    model = "test"

    def embed_passages(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] for _ in texts]


def test_load_embeds_again_an_article_stored_without_embedding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Noura's example: (14/2025, '57') exists with a NULL embedding."""
    stored: list[tuple[str, str]] = []  # the select only returns embedded rows
    session = Mock()
    session.execute.side_effect = [stored] + [SimpleNamespace(rowcount=1)] * 3
    added: list[str | None] = []
    monkeypatch.setattr(
        load_corpus,
        "add_legal_chunk",
        lambda s, chunk, v: added.append(chunk.article_number),
    )
    articles = [Article(NEW, "57", "نص")]
    assert load(session, articles, _Embedder()) == 1
    select_sql = str(session.execute.call_args_list[0].args[0])
    assert "legal_chunks.embedding IS NOT NULL" in select_sql
    delete_sql = str(session.execute.call_args_list[1].args[0])
    assert delete_sql.startswith("DELETE FROM legal_chunks")
    assert "legal_chunks.embedding IS NULL" in delete_sql
    assert added == ["57"]
    session.commit.assert_called_once()


def test_repealed_law_is_recognised_with_its_issuing_articles() -> None:
    assert repealed_laws_in([Article(OLD + ISSUING_SUFFIX, "1", "نص")]) == [
        OLD + ISSUING_SUFFIX
    ]
    assert repealed_laws_in(new_law()) == []


def test_loading_the_repealed_law_needs_keep_repealed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        load_corpus, "read_corpus", lambda path: [Article(OLD, "1", "نص")]
    )
    monkeypatch.setattr(
        load_corpus,
        "embedder_from_env",
        lambda: pytest.fail("refused before any embedding"),
    )
    with pytest.raises(SystemExit) as exc:
        main(["data/labor_law.jsonl"])
    assert exc.value.code == 2
    assert "--keep-repealed" in capsys.readouterr().err
