"""Ollama embedder and corpus loading (SCRUM-459 / SCRUM-460)."""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from services.rag import embedder as emb
from services.rag.embedder import (
    QUERY_PREFIX,
    EmbeddingError,
    OllamaEmbedder,
    normalize_for_embedding,
)

from app.db.vector_store import EMBEDDING_DIMENSIONS
from scripts.load_corpus import SOURCE_NAMES_AR, Article, load, read_corpus

VEC = [0.1] * EMBEDDING_DIMENSIONS


class FakeResponse:
    def __init__(self, payload) -> None:
        self._body = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None


def fake_server(calls: list):
    def urlopen(req, timeout):
        body = json.loads(req.data.decode())
        calls.append((req.full_url, body))
        return FakeResponse({"embeddings": [VEC for _ in body["input"]]})

    return urlopen


def test_normalization_matches_the_model_comparison() -> None:
    assert normalize_for_embedding("إِنْهَاء  العَقْدِ ــ") == "انهاء العقد"
    assert normalize_for_embedding("مستشفى المدينة") == "مستشفي المدينه"


@pytest.mark.anyio
async def test_query_gets_prefix_and_normalization() -> None:
    calls: list = []
    with patch.object(emb.urllib.request, "urlopen", fake_server(calls)):
        vector = await OllamaEmbedder(api_base="http://h:11434/v1/").embed_query(
            "  إنهاء العقد "
        )
    url, body = calls[0]
    assert url == "http://h:11434/api/embed"
    assert body == {
        "model": "snowflake-arctic-embed2",
        "input": [QUERY_PREFIX + "انهاء العقد"],
        "keep_alive": "1h",  # no reload per question
    }
    assert len(vector) == EMBEDDING_DIMENSIONS


def test_passages_have_no_prefix_and_are_batched() -> None:
    calls: list = []
    texts = [f"المادة {i}" for i in range(emb.BATCH_SIZE + 3)]
    with patch.object(emb.urllib.request, "urlopen", fake_server(calls)):
        vectors = OllamaEmbedder().embed_passages(texts)
    assert len(vectors) == len(texts)
    assert [len(body["input"]) for _, body in calls] == [emb.BATCH_SIZE, 3]
    assert not any(t.startswith(QUERY_PREFIX) for _, b in calls for t in b["input"])


@pytest.mark.parametrize(
    "response",
    [
        {"embeddings": [[0.1] * 10]},  # wrong size
        {"embeddings": []},  # wrong count
        {"error": "model not found"},
    ],
)
def test_bad_responses_raise(response) -> None:
    with patch.object(
        emb.urllib.request, "urlopen", lambda req, timeout: FakeResponse(response)
    ):
        with pytest.raises(EmbeddingError):
            OllamaEmbedder().embed_passages(["نص"])


def test_unreachable_server_raises() -> None:
    def down(req, timeout):
        raise emb.urllib.error.URLError("refused")

    with patch.object(emb.urllib.request, "urlopen", down):
        with pytest.raises(EmbeddingError, match="unavailable"):
            OllamaEmbedder().embed_passages(["نص"])


# --- corpus loading --------------------------------------------------------


def test_read_corpus(tmp_path: Path) -> None:
    path = tmp_path / "law.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "source_name": "Egyptian Labor Law 12-2003",
                        "article_number": "111",
                        "text": " نص المادة ",
                    },
                    ensure_ascii=False,
                ),
                "",
                json.dumps({"source_name": "x", "article_number": "1", "text": " "}),
            ]
        ),
        encoding="utf-8",
    )
    assert read_corpus(path) == [
        Article(SOURCE_NAMES_AR["Egyptian Labor Law 12-2003"], "111", "نص المادة")
    ]


def test_real_corpus_file_parses() -> None:
    articles = read_corpus(Path(__file__).parents[1] / "data" / "labor_law.jsonl")
    assert len(articles) == 208
    assert all(a.source_name.startswith("قانون العمل") for a in articles)


def test_load_skips_articles_already_stored() -> None:
    session = Mock()
    session.execute.return_value = [("قانون العمل", "1")]
    embedder = Mock()
    embedder.embed_passages.return_value = [VEC]
    articles = [Article("قانون العمل", "1", "أ"), Article("قانون العمل", "2", "ب")]
    with patch("scripts.load_corpus.add_legal_chunk") as add:
        assert load(session, articles, embedder) == 1
    embedder.embed_passages.assert_called_once_with(["ب"])
    chunk = add.call_args.args[1]
    assert (chunk.source_type, chunk.article_number, chunk.text) == ("law", "2", "ب")
    session.commit.assert_called_once()


def test_load_with_nothing_new_embeds_nothing() -> None:
    session = Mock()
    session.execute.return_value = [("قانون العمل", "1")]
    embedder = Mock()
    assert load(session, [Article("قانون العمل", "1", "أ")], embedder) == 0
    embedder.embed_passages.assert_not_called()
    session.commit.assert_not_called()
