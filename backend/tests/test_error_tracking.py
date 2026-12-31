"""Error tracking sends errors only, and never personal data (SCRUM-601).

A fake transport replaces the SDK's HTTP one, so nothing reaches a network and
the tests read the exact envelope that would have been sent.
"""

import json
import logging
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import sentry_sdk
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sentry_sdk import logger as sentry_logger
from sentry_sdk import metrics, traces
from sentry_sdk.crons import capture_checkin
from sentry_sdk.transport import Transport
from services.llm.exceptions import BudgetExceededError, ProviderTimeoutError
from services.llm.fallback import CircuitBreaker, FallbackProvider
from services.llm.models import LLMMessage
from services.llm.providers.local import LocalLLMProvider
from services.requests.expiry import ExpiryResult
from sqlalchemy import create_engine, text
from starlette.requests import ClientDisconnect
from test_llm_usage import Scripted

from app.auth.dependencies import get_current_user
from app.client.router import chat_stream_response
from app.core import error_tracking
from app.core.config import get_settings
from app.core.error_tracking import (
    ErrorReportingMiddleware,
    init_error_tracking,
    report_error,
    report_script_errors,
)
from app.db.models import User
from app.db.session import get_db
from app.main import app
from scripts import expire_requests, purge_verification_documents

# Not a real project: nothing is ever sent to it.
FAKE_DSN = "https://publickey@errors.invalid/1"

NAME = "منى عبد الرحمن السيد"
PHONE = "01012345678"
NATIONAL_ID = "29805121234567"
CASE_TEXT = "فصلني صاحب العمل بعد بلاغ التحرش"
TOKEN = "SuperSecretBearerToken"
PASSWORD = "P4ssw0rd-Secret"
PERSONAL = (NAME, PHONE, NATIONAL_ID, CASE_TEXT, TOKEN, PASSWORD)


class FakeTransport(Transport):
    sent: list[bytes] = []
    flushes = 0

    def capture_envelope(self, envelope) -> None:
        FakeTransport.sent.append(envelope.serialize())

    def flush(self, timeout, callback=None) -> None:
        FakeTransport.flushes += 1


@pytest.fixture
def configure(monkeypatch):
    """configure(**settings) turns tracking on with the fake transport."""
    monkeypatch.setattr("sentry_sdk.transport.HttpTransport", FakeTransport)
    FakeTransport.sent, FakeTransport.flushes = [], 0

    def turn_on(sentry_dsn=FAKE_DSN, **values):
        settings = get_settings().model_copy(
            update={
                "sentry_dsn": None if sentry_dsn is None else SecretStr(sentry_dsn),
                "sentry_environment": "staging",
                "sentry_release": "abc1234",
                **values,
            }
        )
        init_error_tracking(settings)
        return settings

    yield turn_on
    sentry_sdk.get_global_scope().set_client(None)
    for scope in (sentry_sdk.get_isolation_scope(), sentry_sdk.get_current_scope()):
        scope.clear()


@pytest.fixture
def tracking(configure):
    return configure()


@pytest.fixture
def client():
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


def _readable(raw: bytes) -> str:
    """The envelope as sent, plus its JSON with any \\u escapes undone."""
    lines = raw.decode().splitlines()
    return "\n".join(
        lines + [json.dumps(json.loads(x), ensure_ascii=False) for x in lines]
    )


def _events() -> list[dict]:
    """Every envelope must be exactly one error event, with nothing attached."""
    events = []
    for raw in FakeTransport.sent:
        header, item, payload = (json.loads(x) for x in raw.decode().splitlines())
        assert set(header) == {"event_id", "sent_at"}
        assert item["type"] == "event"
        events.append(payload)
    return events


def _assert_nothing_personal(*more: str) -> None:
    for raw in FakeTransport.sent:
        sent = _readable(raw)
        for value in (*PERSONAL, *more):
            assert value not in sent


def _fail_with_everything():
    """Personal data everywhere an SDK could pick it up: a log line, the scope,
    local variables, database parameters, an LLM call, and a chain of
    exception messages."""
    full_name, password = NAME, PASSWORD  # noqa: F841 (local variables)
    logging.getLogger("app.test").error("Could not save %s", CASE_TEXT)
    sentry_sdk.set_user({"id": NATIONAL_ID, "username": NAME})
    sentry_sdk.set_tag("phone", PHONE)
    sentry_sdk.set_context("case", {"facts": CASE_TEXT})
    sentry_sdk.add_breadcrumb(message=CASE_TEXT, data={"token": TOKEN})
    sentry_sdk.get_isolation_scope().add_attachment(
        bytes=CASE_TEXT.encode(), filename=f"{PHONE}.txt"
    )
    try:
        with create_engine("sqlite://").connect() as connection:
            connection.execute(
                text("SELECT * FROM missing WHERE national_id = :value"),
                {"value": NATIONAL_ID},
            )
    except Exception:
        try:
            LocalLLMProvider(
                model_name="m", api_base="http://127.0.0.1:9", api_key=TOKEN
            ).generate([LLMMessage.user(f"{NAME}: {CASE_TEXT}")])
        except Exception as exc:
            exc.add_note(CASE_TEXT)
            raise ValueError(f"{NAME} {PHONE} {NATIONAL_ID} {PASSWORD}") from exc


def _overridden_db():
    _fail_with_everything()
    yield


# --- What is sent ------------------------------------------------------------------


def test_scrum_601_unhandled_error_is_reported_without_personal_data(
    tracking, client
) -> None:
    app.dependency_overrides[get_db] = _overridden_db

    resp = client.post(
        f"/auth/login?phone={PHONE}&name={NAME}",
        json={"email": f"{PHONE}@example.com", "password": PASSWORD},
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Cookie": f"session={TOKEN}",
            "X-National-Id": NATIONAL_ID,
        },
    )

    assert resp.status_code == 500
    assert resp.text == "Internal Server Error"
    (event,) = _events()
    _assert_nothing_personal("example.com", "national_id", "127.0.0.1", "phone")
    # The whole chain, types only.
    types = [value["type"] for value in event["exception"]["values"]]
    assert types[-1] == "ValueError"
    assert {"ProviderUnavailableError", "OperationalError"} <= set(types)


def test_scrum_601_only_the_allowlist_is_sent(tracking, client) -> None:
    app.dependency_overrides[get_db] = _overridden_db
    client.post("/auth/login", json={"email": "a@example.com", "password": PASSWORD})

    (event,) = _events()
    assert set(event) == {
        "event_id",
        "timestamp",
        "platform",
        "level",
        "environment",
        "release",
        "transaction",
        "tags",
        "exception",
    }
    assert (event["environment"], event["release"]) == ("staging", "abc1234")
    assert event["tags"] == {
        "method": "POST",
        "route": "/auth/login",
        "status_code": "500",
    }
    for value in event["exception"]["values"]:
        assert set(value) <= {"type", "module", "stacktrace"}
        for frame in value["stacktrace"]["frames"]:
            assert set(frame) == {"filename", "function", "module", "lineno", "in_app"}
            assert not frame["filename"].startswith("/")
    last = event["exception"]["values"][-1]["stacktrace"]["frames"][-1]
    assert last["function"] == "_fail_with_everything"


def test_scrum_601_the_route_template_is_sent_never_the_real_url(
    tracking, client
) -> None:
    app.dependency_overrides[get_db] = _overridden_db
    app.dependency_overrides[get_current_user] = lambda: User(
        id=uuid.uuid4(), role="client", email="a@example.com"
    )
    request_id = str(uuid.uuid4())

    assert client.get(f"/client/requests/{request_id}").status_code == 500

    (event,) = _events()
    assert event["transaction"] == "GET /client/requests/{request_id}"
    assert event["tags"]["route"] == "/client/requests/{request_id}"
    _assert_nothing_personal(request_id)


def test_scrum_601_frames_of_our_own_code_are_marked_in_app(tracking) -> None:
    try:
        LocalLLMProvider(model_name="m", api_base="http://127.0.0.1:9").generate(
            [LLMMessage.user("x")]
        )
    except Exception as exc:
        report_error(exc)

    (event,) = _events()
    values = event["exception"]["values"]
    frames = [frame for v in values for frame in v["stacktrace"]["frames"]]
    in_app = {f["module"]: f["in_app"] for f in frames}
    assert in_app["services.llm.providers.local"] is True
    assert in_app["urllib.request"] is False


def test_scrum_601_the_server_folders_are_not_sent(tracking) -> None:
    code = compile("raise RuntimeError", f"/home/{PASSWORD}/job.py", "exec")
    try:
        exec(code, {"__name__": "unknown.job"})
    except RuntimeError as exc:
        report_error(exc)

    (event,) = _events()
    frames = event["exception"]["values"][0]["stacktrace"]["frames"]
    assert frames[-1]["filename"] == "job.py"
    _assert_nothing_personal()


def test_scrum_601_an_unknown_method_or_path_is_not_sent(tracking) -> None:
    async def broken(scope, receive, send):
        raise RuntimeError

    wrapped = TestClient(
        ErrorReportingMiddleware(broken), raise_server_exceptions=False
    )
    wrapped.request(PASSWORD, f"/{PHONE}")

    (event,) = _events()
    assert event["tags"] == {
        "method": "OTHER",
        "route": "unmatched",
        "status_code": "500",
    }
    _assert_nothing_personal()


def test_scrum_601_the_sdk_itself_collects_nothing(tracking, monkeypatch) -> None:
    """Defence in depth: variables, source lines, breadcrumbs and requests are
    already gone before our filter sees the event."""
    raw = []
    allowed = error_tracking._allowed
    monkeypatch.setattr(
        error_tracking, "_allowed", lambda e: raw.append(e) or allowed(e)
    )
    try:
        _fail_with_everything()
    except ValueError as exc:
        report_error(exc)

    (event,) = raw
    assert "request" not in event
    assert not (event.get("breadcrumbs") or {}).get("values")
    assert not event.get("server_name")
    for value in event["exception"]["values"]:
        for frame in value["stacktrace"]["frames"]:
            assert not {"vars", "context_line", "pre_context"} & set(frame)

    options = sentry_sdk.get_client().options
    collected = options["data_collection"]
    assert collected["user_info"] is False
    assert collected["cookies"] == {"mode": "off"}
    assert collected["http_headers"] == {"request": {"mode": "off"}}
    assert collected["http_bodies"] == []
    assert collected["url_query_params"] == {"mode": "off"}
    assert collected["graphql"] == {"document": False, "variables": False}
    assert collected["gen_ai"] == {"inputs": False, "outputs": False}
    assert collected["mcp"] == {"inputs": False, "outputs": False}
    assert collected["database_query_data"] is False
    assert collected["queues"] is False
    assert options["traces_sample_rate"] is None
    assert options["auto_session_tracking"] is False
    assert options["send_client_reports"] is False
    assert sentry_sdk.get_client().integrations == {}


def test_scrum_601_nothing_but_errors_can_be_sent(tracking) -> None:
    """Messages, logs, metrics and spans do not go through ``before_send``."""
    sentry_sdk.capture_message(CASE_TEXT)
    sentry_logger.error(CASE_TEXT)
    metrics.count("cases", 1, attributes={"name": NAME})
    with traces.start_span(name=CASE_TEXT):
        pass
    capture_checkin(monitor_slug=CASE_TEXT, status="ok")
    logging.getLogger("app.test").exception(CASE_TEXT)
    sentry_sdk.get_client().flush()
    sentry_sdk.get_client().close()

    assert FakeTransport.sent == []


def test_scrum_601_the_environment_cannot_widen_what_is_sent(
    configure, monkeypatch
) -> None:
    monkeypatch.setenv("SENTRY_SPOTLIGHT", "1")
    monkeypatch.setenv("SENTRY_DEBUG", "1")
    configure()
    assert sentry_sdk.get_client().spotlight is None
    assert sentry_sdk.get_client().options["debug"] is False


def test_scrum_601_environment_falls_back_to_app_env(configure, monkeypatch) -> None:
    monkeypatch.setenv("SOURCE_VERSION", "guessed")  # the SDK would send this
    configure(sentry_environment="", sentry_release="", app_env="production")
    report_error(RuntimeError())
    (event,) = _events()
    assert event["environment"] == "production"
    assert "release" not in event


def test_scrum_601_the_app_turns_tracking_on_from_the_environment() -> None:
    backend = Path(__file__).resolve().parents[1]
    code = (
        "import app.main, sentry_sdk\n"
        "options = sentry_sdk.get_client().options\n"
        "print(options['dsn'], options['environment'], options['release'])"
    )
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(backend), str(backend.parent)]),
        "SENTRY_DSN": FAKE_DSN,
        "SENTRY_ENVIRONMENT": "staging",
        "SENTRY_RELEASE": "abc1234",
    }
    done = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True
    )
    assert done.stdout.split() == [FAKE_DSN, "staging", "abc1234"], done.stderr


def test_scrum_601_a_malformed_dsn_stops_the_container_before_the_migrations() -> None:
    backend = Path(__file__).resolve().parents[1]
    done = subprocess.run(
        [sys.executable, "-m", "app.core.preflight"],
        cwd=backend,
        env={**os.environ, "PYTHONPATH": str(backend.parent), "SENTRY_DSN": "nonsense"},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 1
    assert "Wrong configuration" in done.stderr


def test_scrum_601_the_app_sends_pending_reports_when_it_stops(tracking) -> None:
    with TestClient(app):
        assert FakeTransport.flushes == 0
    assert FakeTransport.flushes == 1


# --- Failing safely ----------------------------------------------------------------


def test_scrum_601_a_broken_filter_drops_the_event(
    tracking, client, monkeypatch, caplog
) -> None:
    def broken(_event):
        raise RuntimeError(CASE_TEXT)

    monkeypatch.setattr(error_tracking, "_allowed", broken)
    monkeypatch.setattr(logging.getLogger("app.core.error_tracking"), "disabled", False)
    app.dependency_overrides[get_db] = _overridden_db

    resp = client.post("/auth/login", json={"email": "a@example.com", "password": "x"})

    assert resp.status_code == 500
    assert FakeTransport.sent == []
    ours = [r for r in caplog.records if r.name == "app.core.error_tracking"]
    assert [r.getMessage() for r in ours] == [
        "Error event dropped: the filter failed (RuntimeError)"
    ]


def test_scrum_601_a_broken_tracker_never_hides_the_real_error(
    tracking, monkeypatch
) -> None:
    def broken(_exc):
        raise OSError

    monkeypatch.setattr(sentry_sdk, "capture_exception", broken)

    async def failing(scope, receive, send):
        raise KeyError("the real one")

    with pytest.raises(KeyError):
        TestClient(ErrorReportingMiddleware(failing)).get("/")


# --- Off ---------------------------------------------------------------------------


@pytest.mark.parametrize("dsn", [None, "", "  "])
def test_scrum_601_no_dsn_means_fully_off(configure, client, monkeypatch, dsn) -> None:
    def never(*_args, **_kwargs):
        raise AssertionError("the SDK must not be touched")

    monkeypatch.setattr(sentry_sdk, "init", never)
    monkeypatch.setattr(sentry_sdk, "capture_exception", never)
    configure(sentry_dsn=dsn)
    app.dependency_overrides[get_db] = _overridden_db

    resp = client.post("/auth/login", json={"email": "a@example.com", "password": "x"})

    assert (resp.status_code, resp.text) == (500, "Internal Server Error")
    assert not sentry_sdk.is_initialized()
    assert FakeTransport.sent == []


def test_scrum_601_the_test_suite_itself_has_no_dsn() -> None:
    assert not get_settings().sentry_dsn
    assert not sentry_sdk.is_initialized()


# --- What is not reported ----------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        HTTPException(404),
        HTTPException(422),
        HTTPException(503),
        BudgetExceededError(BudgetExceededError.USER_LIMIT_REACHED),
        BudgetExceededError(BudgetExceededError.BUDGET_EXCEEDED),
    ],
)
def test_scrum_601_expected_errors_are_not_reported(tracking, client, error) -> None:
    def refused():
        raise error
        yield

    app.dependency_overrides[get_db] = refused
    body = {"email": "a@example.com", "password": "x"}
    assert client.post("/auth/login", json=body).status_code >= 400
    assert FakeTransport.sent == []


def test_scrum_601_4xx_from_the_framework_is_not_reported(tracking, client) -> None:
    assert client.post("/auth/login", json={}).status_code == 422
    assert client.get("/nope").status_code == 404
    assert client.get("/client/requests").status_code == 401
    assert FakeTransport.sent == []


def test_scrum_601_an_error_with_a_fallback_is_not_reported(tracking) -> None:
    provider = FallbackProvider(
        Scripted(answers=[ProviderTimeoutError() for _ in range(5)]),
        Scripted(name="local", model="qwen", answers=["ok"] * 5),
        CircuitBreaker(),
    )
    for _ in range(5):
        assert provider.generate([LLMMessage.user(CASE_TEXT)]).content == "ok"
    assert FakeTransport.sent == []


def test_scrum_601_a_client_who_left_is_not_an_error(tracking) -> None:
    async def left(scope, receive, send):
        raise ClientDisconnect

    with pytest.raises(ClientDisconnect):
        TestClient(ErrorReportingMiddleware(left)).get("/")
    assert FakeTransport.sent == []


# --- Streaming ---------------------------------------------------------------------


def _streaming_app(error: Exception) -> TestClient:
    router = APIRouter()

    async def events():
        question = CASE_TEXT  # noqa: F841 (a local variable)
        yield {"type": "claim", "text": "x"}
        raise error

    async def plain():
        yield "x"
        raise error

    @router.post("/chat/{conversation_id}")
    async def chat(conversation_id: str):
        return chat_stream_response(events(), Scripted())

    @router.post("/plain/{conversation_id}")
    async def raw(conversation_id: str):
        return StreamingResponse(plain())

    streaming = FastAPI()
    streaming.include_router(router, prefix="/client")
    streaming.add_middleware(ErrorReportingMiddleware)
    return TestClient(streaming, raise_server_exceptions=False)


def test_scrum_601_a_bug_during_the_chat_stream_is_reported_once(tracking) -> None:
    resp = _streaming_app(RuntimeError(CASE_TEXT)).post(f"/client/chat/{PHONE}")

    assert json.loads(resp.text.splitlines()[-1])["type"] == "error"  # as before
    (event,) = _events()
    assert event["transaction"] == "POST /client/chat/{conversation_id}"
    assert event["tags"]["status_code"] == "200"  # it had already started
    _assert_nothing_personal()


def test_scrum_601_any_other_broken_stream_is_reported_once(tracking) -> None:
    _streaming_app(RuntimeError(CASE_TEXT)).post(f"/client/plain/{PHONE}")

    (event,) = _events()
    assert event["transaction"] == "POST /client/plain/{conversation_id}"
    _assert_nothing_personal()


@pytest.mark.parametrize(
    "error",
    [
        ProviderTimeoutError(),
        BudgetExceededError(BudgetExceededError.BUDGET_EXCEEDED),
    ],
)
def test_scrum_601_an_expected_chat_stream_error_is_not_reported(
    tracking, error
) -> None:
    resp = _streaming_app(error).post("/client/chat/1")
    assert json.loads(resp.text.splitlines()[-1])["error"]["code"] == error.code
    assert FakeTransport.sent == []


# --- Scripts -----------------------------------------------------------------------


@pytest.mark.parametrize("script", [expire_requests, purge_verification_documents])
def test_scrum_601_a_crashing_cron_script_is_reported_once(
    configure, monkeypatch, script
) -> None:
    settings = configure()
    monkeypatch.setattr(script, "get_settings", lambda: settings)
    monkeypatch.setattr(script, "get_engine", _fail_with_everything)

    with pytest.raises(ValueError):  # uncaught: Python prints it and exits 1
        script.main([])

    (event,) = _events()
    assert "tags" not in event and "transaction" not in event  # no request
    assert event["exception"]["values"][-1]["type"] == "ValueError"
    assert FakeTransport.flushes == 1  # sent before the process ends
    _assert_nothing_personal()


def test_scrum_601_failed_expiries_are_reported_once_per_run(
    configure, monkeypatch, capsys
) -> None:
    settings = configure()
    monkeypatch.setattr(expire_requests, "get_settings", lambda: settings)
    monkeypatch.setattr(expire_requests, "get_engine", lambda: None)
    monkeypatch.setattr(
        expire_requests,
        "expire_requests",
        lambda *_a, **_k: ExpiryResult(failed=7, first_error=KeyError(CASE_TEXT)),
    )

    assert expire_requests.main([]) == 1

    (event,) = _events()
    assert event["exception"]["values"][-1]["type"] == "KeyError"
    _assert_nothing_personal()
    assert json.loads(capsys.readouterr().out) == {
        "dry_run": False,
        "expired": 0,
        "failed": 7,
        "retry_later": 0,
    }


def test_scrum_601_a_busy_request_is_not_reported(
    configure, monkeypatch, capsys
) -> None:
    settings = configure()
    monkeypatch.setattr(expire_requests, "get_settings", lambda: settings)
    monkeypatch.setattr(expire_requests, "get_engine", lambda: None)
    monkeypatch.setattr(
        expire_requests,
        "expire_requests",
        lambda *_a, **_k: ExpiryResult(retry_later=3),
    )
    assert expire_requests.main([]) == 0
    assert FakeTransport.sent == []


def test_scrum_601_a_script_turns_tracking_on_itself(configure) -> None:
    settings = configure()
    sentry_sdk.get_global_scope().set_client(None)  # as in a new process
    with pytest.raises(RuntimeError), report_script_errors(settings):
        raise RuntimeError
    assert len(_events()) == 1
