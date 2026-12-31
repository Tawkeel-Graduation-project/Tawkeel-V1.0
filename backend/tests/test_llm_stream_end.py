"""How a model stream may end (SCRUM-487, #557 review): only ``[DONE]`` or a
finish reason makes it a complete answer. Anything else is a provider failure.

The real ``OpenAIProvider`` and ``LocalLLMProvider`` talk to a real HTTP server
on loopback, because a dropped connection is what a fake response gets wrong.
"""

import asyncio
import time

import pytest
from model_server import (
    CUT,
    DONE,
    ERROR,
    FINISH,
    delta,
    event,
    model_server,
    openai_of,
    with_fallback,
)
from services.llm.exceptions import ProviderUnavailableError
from services.llm.fallback import CLOSED, OPEN, CircuitBreaker
from services.llm.models import LLMMessage
from services.llm.providers.local import LocalLLMProvider
from services.llm.usage import Meter, configure_meter
from test_llm_usage import NOW, PRICE
from usage_fakes import InMemoryLedger

MSGS = [LLMMessage.user("سؤال")]

# Nothing of the answer was sent: another model can still give it.
BEFORE_TEXT = {
    "html_page": ["<html><body>502 Bad Gateway</body></html>\n"],
    "not_utf8": [b"\xff\xfe\x00garbage\n"],
    "not_an_object": [event("busy"), DONE],
    "not_text": [event({"choices": [{"delta": {"content": 5}}]}), DONE],
    "empty_choices": [event({"choices": []}), DONE],
    "empty_choices_no_end": [event({"choices": []})],
    "stream_error": [ERROR],
    "stream_error_then_done": [ERROR, DONE],  # Ollama ends its errors like this
    "ollama_error_line": ['{"error": "model runner has unexpectedly stopped"}\n'],
    "closed_without_text": [delta("")],
    "nothing_at_all": [],
    "cut_without_text": [delta(""), CUT],
}
# Part of the answer was sent, then it stopped.
AFTER_TEXT = {
    "closed": [delta("أول ")],
    "cut": [delta("أول "), CUT],
    "error": [delta("أول "), ERROR, DONE],
    "damaged_line": [delta("أول "), 'data: {"choices": [{"del\n\n', FINISH, DONE],
}
COMPLETE = {
    "finish_and_done": [delta("كاملة"), FINISH, DONE],
    "done_only": [delta("كاملة"), DONE],
    "finish_only": [delta("كاملة"), FINISH],
    "finish_with_the_text": [delta("كاملة", "stop")],
    "comments_and_fields": [
        ": ping\n\n",
        "event: message\nid: 1\nretry: 100\n" + delta("كاملة"),
        "data:[DONE]\n\n",  # the space after the colon is optional
    ],
    "null_error_and_delta": [
        event({"error": None, "choices": [{"delta": None}]}),
        delta("كاملة"),
        FINISH,
    ],
}


@pytest.fixture
def server():
    with model_server() as state:
        yield state


@pytest.fixture(autouse=True)
def meter():
    m = Meter(InMemoryLedger(), prices={"gpt-x": PRICE}, clock=lambda: NOW)
    configure_meter(m)
    yield m
    configure_meter(None)


def read(provider, how: str) -> tuple[str, bool, Exception | None]:
    """(text, whether a final chunk came, the error) of one stream."""
    got = []

    async def drain() -> None:
        async for chunk in provider.astream(MSGS):
            got.append(chunk)

    error = None
    try:
        if how == "async":
            asyncio.run(drain())
        else:
            for chunk in provider.stream(MSGS):
                got.append(chunk)
    except Exception as exc:
        error = exc
    return "".join(c.delta for c in got), any(c.is_complete for c in got), error


both = pytest.mark.parametrize("how", ["sync", "async"])


@both
@pytest.mark.parametrize("case", BEFORE_TEXT)
def test_no_answer_is_a_failure_and_the_fallback_answers(server, case, how) -> None:
    server.openai = BEFORE_TEXT[case]
    text, complete, error = read(openai_of(server), how)
    assert isinstance(error, ProviderUnavailableError)
    assert (text, complete) == ("", False)
    assert "server error" not in str(error)  # an error body is never quoted

    server.asked.clear()
    breaker = CircuitBreaker(threshold=1)
    text, complete, error = read(with_fallback(server, breaker), how)
    assert (text, complete, error) == ("محلي", True, None)
    assert breaker.state == OPEN  # counted against OpenAI
    assert server.asked == ["openai", "local"]


@both
@pytest.mark.parametrize("case", AFTER_TEXT)
def test_part_of_an_answer_is_never_a_complete_one(server, case, how) -> None:
    server.openai = AFTER_TEXT[case]
    breaker = CircuitBreaker(threshold=1)
    text, complete, error = read(with_fallback(server, breaker), how)
    assert isinstance(error, ProviderUnavailableError)
    assert (text, complete) == ("أول ", False)
    assert server.asked == ["openai"]  # never restarted on the other model
    assert breaker.state == OPEN


@both
@pytest.mark.parametrize("case", COMPLETE)
@pytest.mark.parametrize("who", ["openai", "local"])
def test_done_or_a_finish_reason_completes_an_answer(server, who, case, how) -> None:
    setattr(server, who, COMPLETE[case])
    provider = (
        openai_of(server) if who == "openai" else LocalLLMProvider(api_base=server.url)
    )
    assert read(provider, how) == ("كاملة", True, None)


@both
def test_the_local_model_is_held_to_the_same_rule(server, how) -> None:
    server.local = [delta("نصف ")]
    text, complete, error = read(LocalLLMProvider(api_base=server.url), how)
    assert isinstance(error, ProviderUnavailableError)
    assert (text, complete) == ("نصف ", False)


@both
def test_a_caller_who_stops_is_not_a_provider_failure(server, how) -> None:
    def slowly() -> str:
        time.sleep(0.02)
        return delta("كلمة ")

    server.openai = [slowly] * 100  # and no end: it would fail if read to the end
    breaker = CircuitBreaker(threshold=1)
    provider = with_fallback(server, breaker)

    async def leave() -> None:
        chunks = provider.astream(MSGS)
        await anext(chunks)
        await chunks.aclose()

    async def cancelled() -> None:
        async def drain() -> None:
            async for _ in provider.astream(MSGS):
                pass

        task = asyncio.create_task(drain())
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    if how == "async":
        asyncio.run(leave())
        asyncio.run(cancelled())
    else:
        chunks = provider.stream(MSGS)
        next(chunks)
        chunks.close()
    assert (breaker.state, breaker._failures) == (CLOSED, [])
    assert "local" not in server.asked
