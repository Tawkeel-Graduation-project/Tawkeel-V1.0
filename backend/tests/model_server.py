"""A model server on loopback with the real providers in front of it: how a
stream ends (SCRUM-487) is what a fake HTTP response gets wrong."""

import http.server
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace

from services.llm.fallback import CircuitBreaker, FallbackProvider
from services.llm.providers.local import LocalLLMProvider
from services.llm.providers.openai import OpenAIProvider
from services.llm.usage import MeteredProvider

DONE = "data: [DONE]\n\n"


def event(data) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def delta(text: str, finish_reason: str | None = None) -> str:
    return event(
        {"choices": [{"delta": {"content": text}, "finish_reason": finish_reason}]}
    )


FINISH = event({"choices": [{"delta": {}, "finish_reason": "stop"}]})
ERROR = event({"error": {"message": "server error", "type": "server_error"}})
CUT = object()  # the connection breaks here, inside the HTTP body


@contextmanager
def model_server() -> Iterator[SimpleNamespace]:
    """``.openai`` and ``.local``: what each model's stream sends. OpenAI is
    told apart by its key. ``.asked`` lists who was called."""
    state = SimpleNamespace(openai=[], local=[delta("محلي"), FINISH, DONE], asked=[])

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args) -> None:
            pass

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            who = "openai" if "Authorization" in self.headers else "local"
            state.asked.append(who)
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                for part in getattr(state, who):
                    if part is CUT:
                        self.wfile.flush()
                        return  # no last chunk: the body is cut short
                    if callable(part):
                        part = part()
                    data = part if isinstance(part, bytes) else part.encode()
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
            except OSError:
                pass  # the caller left

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
    state.url = f"http://127.0.0.1:{httpd.server_port}"
    try:
        yield state
    finally:
        httpd.shutdown()
        httpd.server_close()


def openai_of(server) -> OpenAIProvider:
    return OpenAIProvider(
        model_name="gpt-x",
        api_key="sk-test",
        api_base=server.url,
        allow_unredacted=True,
        max_attempts=1,
        timeout=5,
    )


def with_fallback(server, breaker: CircuitBreaker) -> FallbackProvider:
    return FallbackProvider(
        MeteredProvider(openai_of(server)),
        MeteredProvider(LocalLLMProvider(api_base=server.url, timeout=5)),
        breaker,
    )
