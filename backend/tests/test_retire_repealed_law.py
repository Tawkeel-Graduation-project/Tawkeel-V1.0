"""SCRUM-508: loading Labour Law 14/2025 removes the repealed Law 12/2003.

The old law's articles (and its issuing articles) are deleted only once every
article of the new law is stored, so the chat always has a labour law.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.load_corpus import (
    DEFAULT_CORPUS,
    ISSUING_SUFFIX,
    REPEALED_BY,
    Article,
    read_corpus,
    repealed_sources,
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
    assert retire_repealed(session, new_law()) == 216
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
        retire_repealed(session, new_law())
    assert session.execute.call_count == 1  # only the select, no delete
    session.commit.assert_not_called()


def test_a_law_that_repeals_nothing_touches_nothing() -> None:
    session = Mock()
    assert retire_repealed(session, [Article(OLD, "1", "نص")]) == 0
    session.execute.assert_not_called()
