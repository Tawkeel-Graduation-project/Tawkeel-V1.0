"""Ollama embedder and corpus loading (SCRUM-459 / SCRUM-460)."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from services.llm import outbound
from services.llm.exceptions import LLMConfigurationError, OutboundBlockedError
from services.llm.redaction.outbound_filter import build_default_outbound_filter
from services.llm.redaction.store import InMemoryPlaceholderStore
from services.rag import embedder as emb
from services.rag.embedder import (
    QUERY_PREFIX,
    EmbeddingError,
    OllamaEmbedder,
    OpenAIEmbedder,
    build_embedder,
    normalize_for_embedding,
)

from app.core.config import Settings
from app.db.vector_store import EMBEDDING_DIMENSIONS
from scripts import load_corpus
from scripts.load_corpus import (
    SOURCE_NAMES_AR,
    Article,
    embedder_from_env,
    load,
    read_corpus,
    replace,
)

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


# --- OpenAI ------------------------------------------------------------------

KEY = "sk-test-SECRET-key-123"
PHONE = "01012345678"


@pytest.fixture
def openai_server(monkeypatch):
    """A fake embeddings API: records calls, answers with rows in reverse order."""
    fake = SimpleNamespace(calls=[], outcomes=[])

    def urlopen(req, timeout):
        fake.calls.append((req, json.loads(req.data.decode())))
        outcome = fake.outcomes.pop(0) if fake.outcomes else None
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            return FakeResponse(outcome)
        rows = [
            {"index": i, "embedding": [float(i)] + VEC[1:]}
            for i in range(len(fake.calls[-1][1]["input"]))
        ]
        return FakeResponse({"data": rows[::-1]})

    monkeypatch.setattr(emb.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(outbound, "_filter", None)
    monkeypatch.setattr(outbound, "_warned", False)
    return fake


def _http_error(code: int) -> Exception:
    return emb.urllib.error.HTTPError("https://x", code, f"key {KEY}", {}, None)


def test_openai_passages_request_and_order(openai_server) -> None:
    texts = [f"إِنْهَاء {i}" for i in range(emb.BATCH_SIZE + 2)]
    # No outbound filter registered: published law needs none.
    vectors = OpenAIEmbedder(api_key=KEY, api_base="https://o/v1/").embed_passages(
        texts
    )
    req, body = openai_server.calls[0]
    assert req.full_url == "https://o/v1/embeddings"
    assert req.get_header("Authorization") == f"Bearer {KEY}"
    assert body["model"] == "text-embedding-3-small"
    assert body["dimensions"] == EMBEDDING_DIMENSIONS
    assert body["input"][0] == "انهاء 0"
    assert [len(b["input"]) for _, b in openai_server.calls] == [emb.BATCH_SIZE, 2]
    # Matched by index, not by the order of the rows.
    assert [v[0] for v in vectors] == [*map(float, range(emb.BATCH_SIZE)), 0.0, 1.0]


@pytest.mark.anyio
async def test_openai_question_is_redacted_before_sending(
    openai_server, monkeypatch
) -> None:
    monkeypatch.setenv("REDACTION_ENCRYPTION_KEY", "e" * 40)
    monkeypatch.setenv("REDACTION_HMAC_KEY", "h" * 40)
    outbound.register_outbound_filter(
        build_default_outbound_filter(store=InMemoryPlaceholderStore())
    )
    vector = await OpenAIEmbedder(api_key=KEY).embed_query(
        f"رقمي {PHONE} وعايز أعرف مدة الإخطار"
    )
    sent = openai_server.calls[0][1]["input"][0]
    assert PHONE not in sent
    assert "مده الاخطار" in sent  # normalized, no "query: " prefix
    assert not sent.startswith(QUERY_PREFIX)
    assert len(vector) == EMBEDDING_DIMENSIONS


@pytest.mark.anyio
async def test_openai_question_is_never_sent_without_a_filter(openai_server) -> None:
    with pytest.raises(OutboundBlockedError):
        await OpenAIEmbedder(api_key=KEY).embed_query("سؤال")
    assert openai_server.calls == []


def test_openai_retries_then_succeeds(openai_server) -> None:
    openai_server.outcomes = [_http_error(503)]
    embedder = OpenAIEmbedder(api_key=KEY, retry_backoff=0)
    assert len(embedder.embed_passages(["نص"])) == 1
    assert len(openai_server.calls) == 2


@pytest.mark.parametrize(
    "outcome",
    [
        {"data": []},
        {"data": [{"index": 0, "embedding": [0.1] * 1536}]},  # dimensions ignored
        {"data": [{"embedding": VEC}]},
        {"error": {"message": "x"}},
        [],
    ],
)
def test_openai_bad_responses_raise(openai_server, outcome) -> None:
    openai_server.outcomes = [outcome]
    with pytest.raises(EmbeddingError):
        OpenAIEmbedder(api_key=KEY).embed_passages(["نص"])


def test_openai_errors_do_not_show_the_key(openai_server) -> None:
    openai_server.outcomes = [_http_error(401)]
    embedder = OpenAIEmbedder(api_key=KEY)
    with pytest.raises(EmbeddingError) as err:
        embedder.embed_passages(["نص"])
    assert KEY not in str(err.value) + repr(embedder)
    assert len(openai_server.calls) == 1  # a refused key is not retried


def _settings(**kwargs) -> Settings:
    defaults = {
        "database_url": "postgresql://test:test@localhost:5432/test",
        "jwt_secret_key": "abcdefgh" * 4,
        "embedding_provider": "openai",
        "openai_api_key": KEY,
        "llm_allow_unredacted": True,
    }
    return Settings(_env_file=None, **(defaults | kwargs))


def test_build_embedder_follows_the_settings(openai_server) -> None:
    assert isinstance(
        build_embedder(_settings(embedding_provider="ollama")), OllamaEmbedder
    )
    assert _settings(embedding_provider="").embedding_provider == "ollama"
    embedder = build_embedder(
        _settings(embedding_provider="OpenAI", openai_embedding_model="other")
    )
    assert isinstance(embedder, OpenAIEmbedder)
    assert embedder.model == "other"


def test_openai_embeddings_need_a_key_and_a_filter(openai_server) -> None:
    with pytest.raises(LLMConfigurationError, match="EMBEDDING_PROVIDER"):
        build_embedder(_settings(openai_api_key=None))
    with pytest.raises(LLMConfigurationError, match="SCRUM-483"):
        build_embedder(_settings(llm_allow_unredacted=False))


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


def test_replace_embeds_before_touching_the_database() -> None:
    session = Mock()
    embedder = Mock()
    embedder.embed_passages.side_effect = EmbeddingError("down")
    with pytest.raises(EmbeddingError):
        replace(session, [Article("قانون العمل", "1", "أ")], embedder)
    with pytest.raises(ValueError, match="nothing was replaced"):
        replace(session, [], embedder)
    assert session.mock_calls == []


def test_replace_needs_the_files(capsys) -> None:
    with pytest.raises(SystemExit):
        load_corpus.main(["--replace"])
    assert "needs the law files" in capsys.readouterr().err


def test_corpus_embedder_from_env(monkeypatch) -> None:
    for name in ("EMBEDDING_PROVIDER", "OPENAI_EMBEDDING_MODEL", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert isinstance(embedder_from_env(), OllamaEmbedder)
    monkeypatch.setenv("EMBEDDING_PROVIDER", "openai")
    with pytest.raises(LLMConfigurationError, match="OPENAI_API_KEY"):
        embedder_from_env()
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    embedder = embedder_from_env()
    assert isinstance(embedder, OpenAIEmbedder)
    assert embedder.model == "text-embedding-3-small"
