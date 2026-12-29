"""Migrations can run from several starting containers at once (SCRUM-599)."""

import os
import re
import runpy
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

BACKEND_DIR = Path(__file__).resolve().parents[1]

test_db_url = os.environ.get("TEST_DATABASE_URL")
if not test_db_url:
    if os.environ.get("CI"):
        pytest.fail(
            "TEST_DATABASE_URL is required in CI but was not set.", pytrace=False
        )
    pytest.skip(
        "TEST_DATABASE_URL is not set; skipping database integration tests.",
        allow_module_level=True,
    )


@pytest.fixture
def empty_database():
    """A new, empty database next to the test one; dropped afterwards."""
    url = make_url(test_db_url).set(drivername="postgresql+psycopg")
    name = f"migrate_{uuid.uuid4().hex[:12]}"
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f"CREATE DATABASE {name}"))
    try:
        yield url.set(database=name)
    finally:
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        admin.dispose()


def _plain(url) -> str:
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


def _start(url, *arguments: str, **extra_env: str) -> subprocess.Popen:
    env = os.environ | {
        "DATABASE_URL": _plain(url),
        "MIGRATION_DATABASE_URL": "",
        "MIGRATION_LOCK_TIMEOUT": "",
        "MIGRATION_DEADLINE_SECONDS": "",
        "ALLOW_UNKNOWN_DB_REVISION": "",
        "PYTHONPATH": str(BACKEND_DIR.parent),
    }
    return subprocess.Popen(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=BACKEND_DIR,
        env=env | extra_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _finish(run: subprocess.Popen) -> tuple[int, str]:
    output = run.communicate(timeout=120)[0]
    return run.returncode, output


# As in docker-entrypoint.sh.
CONTAINER_UPGRADE = ("upgrade", "head")


ENTRYPOINT = BACKEND_DIR / "docker-entrypoint.sh"


def test_the_image_starts_with_the_script_tested_here() -> None:
    dockerfile = (BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert 'CMD ["sh", "/app/docker-entrypoint.sh"]' in dockerfile
    assert "backend/docker-entrypoint.sh /app/docker-entrypoint.sh" in dockerfile
    assert b"\r" not in ENTRYPOINT.read_bytes()  # sh in the container can't read it
    steps = "\n    run python -m app.core.preflight\n    run alembic upgrade head\n"
    assert steps in ENTRYPOINT.read_text(encoding="utf-8")


def _start_container_command(tmp_path, value: str | None) -> tuple[int, list[str], str]:
    """Run the image's script with stand-ins for its commands: the exit code, what
    ran, and the output."""
    shell = shutil.which("sh")
    if shell is None:
        pytest.skip("needs a POSIX shell")
    # Functions, not files on PATH, so this also runs in Git Bash on Windows.
    stand_ins = "".join(
        f'{command}() {{ echo "ran {command}"; }}\n'
        for command in ("python", "alembic", "server")
    )
    script = ENTRYPOINT.read_text(encoding="utf-8")
    assert script.count("\nexec uvicorn") == 1
    env = {k: v for k, v in os.environ.items() if k != "MIGRATE_ON_START"}
    if value is not None:
        env["MIGRATE_ON_START"] = value
    done = subprocess.run(
        [shell, "-c", stand_ins + script.replace("\nexec uvicorn", "\nserver")],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    ran = re.findall(r"^ran (\w+)", done.stdout, re.M)
    return done.returncode, ran, done.stderr


@pytest.mark.parametrize(
    ("value", "code", "ran"),
    [
        *[
            (v, 0, ["python", "alembic", "server"])
            for v in (None, "", "true", "TRUE", "1")
        ],
        *[(v, 0, ["server"]) for v in ("false", "False", "FALSE", "0", "no", "off")],
        *[(v, 1, []) for v in ("flase", "2", " ")],
    ],
)
def test_migrate_on_start_values(tmp_path, value, code, ran) -> None:
    result, commands, error = _start_container_command(tmp_path, value)
    assert (result, commands) == (code, ran), error
    assert ("MIGRATE_ON_START must be" in error) == (code != 0)


def _run_entrypoint(url, **extra_env: str) -> tuple[int, str]:
    """The image's own script with the real preflight and alembic."""
    shell = shutil.which("sh")
    if shell is None:
        pytest.skip("needs a POSIX shell")
    done = subprocess.run(
        [shell, str(ENTRYPOINT)],
        cwd=BACKEND_DIR,
        env=os.environ
        | {
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
            "DATABASE_URL": _plain(url),
            "MIGRATE_ON_START": "true",
            "PYTHONPATH": str(BACKEND_DIR.parent),
        }
        | extra_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=120,
    )
    return done.returncode, done.stdout


OPENAI = {
    "LLM_PROVIDER": "openai",
    "LLM_ALLOW_UNREDACTED": "false",
    "OPENAI_API_KEY": "sk-test",
    "OPENAI_MODEL": "gpt-test",
    "LLM_PRICES": '{"gpt-test": {"input_per_1m_usd": 1, "output_per_1m_usd": 2}}',
    "LLM_MONTHLY_BUDGET_USD": "5",
}


def test_a_wrong_setting_stops_the_container_before_it_migrates(
    empty_database,
) -> None:
    for step in (("upgrade", "head"), ("downgrade", "-1")):
        code, output = _finish(_start(empty_database, *step))
        assert code == 0, output
    engine = create_engine(empty_database)

    def revision() -> str:
        with engine.connect() as connection:
            return connection.scalar(text("SELECT version_num FROM alembic_version"))

    before = revision()
    assert before
    for setting, extra_env in (
        ("VERIFICATION_ENCRYPTION_KEY", {}),
        ("REDACTION_HMAC_KEY", OPENAI),
        ("OPENAI_API_KEY", OPENAI),
    ):
        code, output = _run_entrypoint(empty_database, **(extra_env | {setting: ""}))
        assert code == 1 and setting in output, output
        assert "Running upgrade" not in output and "Uvicorn" not in output
        assert revision() == before
    engine.dispose()


@pytest.mark.parametrize("extra_env", [{"LLM_PROVIDER": "mock"}, OPENAI])
def test_the_preflight_needs_no_database(extra_env) -> None:
    done = subprocess.run(
        [sys.executable, "-m", "app.core.preflight"],
        cwd=BACKEND_DIR,
        env=os.environ
        | {
            "DATABASE_URL": "postgresql://user:password@127.0.0.1:1/none",
            "PYTHONPATH": str(BACKEND_DIR.parent),
        }
        | extra_env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr


def test_the_tests_never_use_the_owner_url_from_the_shell(monkeypatch) -> None:
    monkeypatch.setenv("MIGRATION_DATABASE_URL", "postgresql://owner@real/db")
    runpy.run_path(str(BACKEND_DIR / "tests" / "conftest.py"))
    assert "MIGRATION_DATABASE_URL" not in os.environ


def test_compose_does_not_pass_the_host_url_to_the_container() -> None:
    """MIGRATION_DATABASE_URL in .env says localhost; the container needs db."""
    compose = (BACKEND_DIR.parent / "docker-compose.yml").read_text(encoding="utf-8")
    assert "MIGRATION_DATABASE_URL: ${CONTAINER_MIGRATION_DATABASE_URL:-}" in compose
    assert "${MIGRATION_DATABASE_URL" not in compose
    assert "DATABASE_URL: ${CONTAINER_DATABASE_URL:-postgresql://" in compose
    assert "${DATABASE_URL" not in compose


def test_all_the_waiting_is_shorter_than_the_healthcheck_grace() -> None:
    compose = (BACKEND_DIR.parent / "docker-compose.yml").read_text(encoding="utf-8")
    env_py = (BACKEND_DIR / "alembic" / "env.py").read_text(encoding="utf-8")
    wait = re.search(r"\$\{MIGRATION_LOCK_TIMEOUT:-(\d+)s\}", compose)[1]
    grace = re.search(r"start_period: (\d+)s", compose)[1]
    assert f'"MIGRATION_LOCK_TIMEOUT") or "{wait}s"' in env_py
    deadline = re.search(r"\$\{MIGRATION_DEADLINE_SECONDS:-(\d+)\}", compose)[1]
    assert f'"MIGRATION_DEADLINE_SECONDS") or {deadline})' in env_py
    # The rest is for the app's own start.
    assert int(wait) < int(deadline) <= int(grace) - 30


def test_compose_stops_restarting_a_container_that_cannot_start() -> None:
    compose = (BACKEND_DIR.parent / "docker-compose.yml").read_text(encoding="utf-8")
    assert re.findall(r"^ +restart: (.+)$", compose, re.M) == ["on-failure:5"]


def test_a_container_gives_up_after_the_lock_timeout(empty_database) -> None:
    engine = create_engine(empty_database)
    with engine.connect() as other:
        other.execute(text("SELECT pg_advisory_xact_lock(599599)"))
        run = _start(empty_database, *CONTAINER_UPGRADE, MIGRATION_LOCK_TIMEOUT="300ms")
        code, output = _finish(run)
        other.rollback()
    engine.dispose()
    assert code != 0 and "LockNotAvailable" in output


def _quick_config(folder: Path, table_lock_seconds: str = "0.2") -> str:
    """The same env.py with much shorter waits; returns the path of its ini."""
    shutil.copytree(BACKEND_DIR / "alembic", folder / "alembic")
    env_py = folder / "alembic" / "env.py"
    source = env_py.read_text(encoding="utf-8")
    for old, new in (
        ("TABLE_LOCK_SECONDS = 5", f"TABLE_LOCK_SECONDS = {table_lock_seconds}"),
        ("RETRY_WAIT_SECONDS = 3", "RETRY_WAIT_SECONDS = 0.3"),
    ):
        assert source.count(old) == 1
        source = source.replace(old, new)
    env_py.write_text(source, encoding="utf-8")
    ini = (BACKEND_DIR / "alembic.ini").read_text(encoding="utf-8")
    (folder / "alembic.ini").write_text(
        ini.replace("%(here)s/alembic", (folder / "alembic").as_posix()),
        encoding="utf-8",
    )
    return str(folder / "alembic.ini")


def test_a_busy_table_is_tried_again(empty_database, tmp_path) -> None:
    """The upgrade succeeds once the table is free, and gives up if it never is."""
    ini = _quick_config(tmp_path)
    code, output = _finish(_start(empty_database, *CONTAINER_UPGRADE))
    assert code == 0, output
    engine = create_engine(empty_database)
    with engine.connect() as other:
        other.execute(text("UPDATE alembic_version SET version_num = version_num"))
        code, output = _finish(_start(empty_database, "-c", ini, "downgrade", "-1"))
        assert code != 0 and "LockNotAvailable" in output
        assert output.count("Trying again") == 4  # five attempts, then it fails

        run = _start(empty_database, "-c", ini, "downgrade", "-1")
        seen = _read_until(run, "Trying again")
        other.rollback()
    code, output = _finish(run)
    assert code == 0, seen + output
    engine.dispose()


def test_a_deadlock_is_tried_again(empty_database, tmp_path) -> None:
    """A real one: the migration has table a and wants b, another session has b and
    wants a. PostgreSQL ends the migration, and the second attempt succeeds."""
    ini = _quick_config(tmp_path, table_lock_seconds="30")  # not the lock_timeout
    code, output = _finish(_start(empty_database, *CONTAINER_UPGRADE))
    assert code == 0, output
    engine = create_engine(empty_database)
    with engine.begin() as connection:
        head = connection.scalar(text("SELECT version_num FROM alembic_version"))
        connection.execute(
            text("CREATE TABLE deadlock_a (); CREATE TABLE deadlock_b ()")
        )
    (tmp_path / "alembic" / "versions" / "deadlock.py").write_text(
        "from alembic import op\n"
        'revision = "deadlock"\n'
        f'down_revision = "{head}"\n'
        "def upgrade():\n"
        '    op.execute("LOCK TABLE deadlock_a")\n'
        '    op.execute("LOCK TABLE deadlock_b")\n',
        encoding="utf-8",
    )
    waiting = text(
        "SELECT count(*) FROM pg_locks"
        " WHERE relation = 'deadlock_b'::regclass AND NOT granted"
    )
    with engine.connect() as other, engine.connect() as watcher:
        # The session that looks for a deadlock first is the one that ends: the
        # migration after 3 seconds, long before the other one.
        other.execute(text("SET LOCAL deadlock_timeout = '60s'"))
        other.execute(text("LOCK TABLE deadlock_b"))
        run = _start(
            empty_database,
            *("-c", ini, *CONTAINER_UPGRADE),
            PGOPTIONS="-c deadlock_timeout=3s",
        )
        deadline = time.monotonic() + 60
        while not watcher.scalar(waiting):
            assert run.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        other.execute(text("LOCK TABLE deadlock_a"))  # until the migration ends
        other.rollback()
    code, output = _finish(run)
    assert code == 0, output
    assert "a deadlock with another session (attempt 1 of 5)" in output
    assert output.count("Trying again") == 1
    with engine.connect() as connection:
        version = connection.scalar(text("SELECT version_num FROM alembic_version"))
    engine.dispose()
    assert version == "deadlock"


def _read_until(run: subprocess.Popen, wanted: str) -> str:
    seen = ""
    for line in run.stdout:
        seen += line
        if wanted in line:
            return seen
    raise AssertionError(f"{wanted!r} not in: {seen}")


@pytest.mark.parametrize("limit", ["60s", "0"])  # "0" is no limit of its own
def test_one_deadline_covers_every_attempt(empty_database, tmp_path, limit) -> None:
    """A busy table, and then another container has the turn: the second wait must
    not start from zero again."""
    ini = _quick_config(tmp_path)
    code, output = _finish(_start(empty_database, *CONTAINER_UPGRADE))
    assert code == 0, output
    engine = create_engine(empty_database)
    with engine.connect() as table, engine.connect() as turn:
        table.execute(text("UPDATE alembic_version SET version_num = version_num"))
        run = _start(
            empty_database,
            *("-c", ini, "downgrade", "-1"),
            MIGRATION_LOCK_TIMEOUT=limit,
            MIGRATION_DEADLINE_SECONDS="6",
        )
        _read_until(run, "Trying again")  # the turn is free during the pause
        started = time.monotonic()
        turn.execute(text("SELECT pg_advisory_xact_lock(599599)"))
        code, output = _finish(run)
        waited = time.monotonic() - started
        table.rollback()
        turn.rollback()
    engine.dispose()
    assert code != 0 and "LockNotAvailable" in output
    assert 2 < waited < 20, output  # the deadline, not the first error or 60s


def test_no_new_attempt_starts_after_the_deadline(empty_database, tmp_path) -> None:
    ini = _quick_config(tmp_path)
    code, output = _finish(_start(empty_database, *CONTAINER_UPGRADE))
    assert code == 0, output
    engine = create_engine(empty_database)
    with engine.connect() as other:
        other.execute(text("UPDATE alembic_version SET version_num = version_num"))
        run = _start(
            empty_database,
            *("-c", ini, "downgrade", "-1"),
            MIGRATION_DEADLINE_SECONDS="0.1",
        )
        code, output = _finish(run)
        other.rollback()
    engine.dispose()
    assert code != 0 and "LockNotAvailable" in output
    assert "Trying again" not in output


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX signals")
def test_stopping_the_container_during_a_migration_is_quick_and_clean(
    empty_database,
) -> None:
    """The image's own script and the real alembic: SIGTERM reaches it, PostgreSQL
    forgets the session at once, and the app is not started."""
    engine = create_engine(empty_database)
    sessions = text(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
        " AND database = (SELECT oid FROM pg_database"
        " WHERE datname = current_database())"
    )
    path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    with engine.connect() as other:
        other.execute(text("SELECT pg_advisory_xact_lock(599599)"))
        run = subprocess.Popen(
            ["sh", str(ENTRYPOINT)],
            cwd=BACKEND_DIR,
            env=os.environ
            | {
                "PATH": path,
                "DATABASE_URL": _plain(empty_database),
                "MIGRATE_ON_START": "true",
                "MIGRATION_LOCK_TIMEOUT": "60s",
                "PYTHONPATH": str(BACKEND_DIR.parent),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.monotonic() + 60
        while not other.scalar(sessions):
            assert run.poll() is None and time.monotonic() < deadline
            time.sleep(0.1)
        started = time.monotonic()
        run.send_signal(signal.SIGTERM)
        output = run.communicate(timeout=30)[0]
        assert time.monotonic() - started < 8  # docker kills after 10
        assert run.returncode == 143, output
        assert "the app was not started" in output
        assert "Uvicorn" not in output
        assert other.scalar(sessions) == 0  # while the lock is still taken
        other.rollback()
    engine.dispose()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _copy(source: socket.socket, target: socket.socket) -> None:
    try:
        while data := source.recv(65536):
            target.sendall(data)
        target.shutdown(socket.SHUT_WR)
    except OSError:
        pass  # the other direction ended first


def _say(client: socket.socket, message: str) -> None:
    """Answer like a PostgreSQL that is up but takes no connections: 57P03 while it
    starts or stops, 53300 when every connection is in use. "" hangs up."""
    if not message:
        return
    state = "57P03" if message.startswith("the database system is") else "53300"
    while True:
        size, code = struct.unpack("!II", client.recv(8, socket.MSG_WAITALL))
        client.recv(size - 8, socket.MSG_WAITALL) if size > 8 else None
        if code not in (80877103, 80877104):  # not a request for SSL or GSSAPI
            break
        client.sendall(b"N")
    fields = f"SFATAL\0VFATAL\0C{state}\0M{message}\0\0".encode()
    client.sendall(b"E" + struct.pack("!I", len(fields) + 4) + fields)


@contextmanager
def _database_on(port: int, *answers: str):
    """The test database on another port; first it gives these answers instead."""
    url = make_url(test_db_url)
    waiting = list(answers)
    server = socket.create_server(("127.0.0.1", port))

    def serve(client: socket.socket) -> None:
        with client:
            if waiting:
                return _say(client, waiting.pop(0))
            with socket.create_connection((url.host, url.port or 5432)) as real:
                back = threading.Thread(target=_copy, args=(real, client), daemon=True)
                back.start()
                _copy(client, real)
                back.join(10)

    def accept() -> None:
        while True:
            try:
                client = server.accept()[0]
            except OSError:
                return  # closed
            threading.Thread(target=serve, args=(client,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield
    finally:
        server.close()


def test_a_database_that_comes_up_later_is_waited_for(empty_database) -> None:
    """Refused at first; then up, but starting and recovering; then ready."""
    port = _free_port()
    run = _start(empty_database.set(host="127.0.0.1", port=port), *CONTAINER_UPGRADE)
    seen = _read_until(run, "trying again")
    with _database_on(
        port,
        "the database system is starting up",
        "the database system is not yet accepting connections",
        "the database system is in recovery mode",
    ):
        code, output = _finish(run)
    output = seen + output
    assert code == 0, output
    assert "starting up" in output and "in recovery mode" in output
    assert "Running upgrade" in output


def test_a_database_with_no_free_connection_is_waited_for(empty_database) -> None:
    port = _free_port()
    with _database_on(
        port,
        "sorry, too many clients already",
        "remaining connection slots are reserved for roles with the SUPERUSER"
        " attribute",
        "remaining connection slots are reserved for non-replication superuser"
        " connections",  # before PostgreSQL 16
        'too many connections for role "tawkeel"',
        'too many connections for database "tawkeel"',
    ):
        away = empty_database.set(host="127.0.0.1", port=port)
        code, output = _finish(_start(away, *CONTAINER_UPGRADE))
    assert code == 0, output
    assert output.count("trying again") == 5
    assert "too many clients" in output and "slots are reserved" in output
    assert "connections for role" in output and "connections for database" in output
    assert "Running upgrade" in output


def test_a_database_that_stays_full_ends_at_the_deadline(empty_database) -> None:
    port = _free_port()
    with _database_on(port, *["sorry, too many clients already"] * 50):
        away = empty_database.set(host="127.0.0.1", port=port)
        started = time.monotonic()
        code, output = _finish(
            _start(away, *CONTAINER_UPGRADE, MIGRATION_DEADLINE_SECONDS="5")
        )
    assert code != 0 and "no time left" in output, output
    assert "trying again" in output and "too many clients" in output
    assert time.monotonic() - started < 25


def test_an_unreachable_database_ends_at_the_deadline(empty_database) -> None:
    """Nothing listens on the port, and the password stays out of the log."""
    away = empty_database.set(host="127.0.0.1", port=_free_port(), password="hunter2")
    started = time.monotonic()
    code, output = _finish(
        _start(away, *CONTAINER_UPGRADE, MIGRATION_DEADLINE_SECONDS="5")
    )
    assert code != 0 and "no time left" in output
    assert "hunter2" not in output
    assert time.monotonic() - started < 25


def test_a_host_that_never_answers_can_not_outlast_the_deadline(
    empty_database,
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as silent:  # never accepts
        port = silent.getsockname()[1]
        away = empty_database.set(host="127.0.0.1", port=port)
        started = time.monotonic()
        code, output = _finish(
            _start(away, *CONTAINER_UPGRADE, MIGRATION_DEADLINE_SECONDS="3")
        )
    assert code != 0 and "no time left" in output, output
    assert time.monotonic() - started < 25


def test_a_refused_login_is_not_tried_again(empty_database) -> None:
    for wrong in (
        empty_database.set(username="no_such_user"),
        empty_database.set(database="no_such_database"),
    ):
        code, output = _finish(_start(wrong, *CONTAINER_UPGRADE))
        assert code != 0 and "FATAL" in output
        assert "trying again" not in output


def _ask_for_a_password(server: socket.socket, tls_answer: bytes) -> None:
    """A PostgreSQL that answers a request for SSL and then wants a password."""
    while True:
        try:
            client = server.accept()[0]
        except OSError:
            return  # closed
        with client:
            while header := client.recv(8, socket.MSG_WAITALL):
                size, code = struct.unpack("!II", header)
                if code == 80877103:  # SSL
                    client.sendall(tls_answer)
                elif code == 80877104:  # GSSAPI
                    client.sendall(b"N")
                else:
                    client.recv(size - 8, socket.MSG_WAITALL)
                    client.sendall(b"R" + struct.pack("!II", 8, 3))
                    client.recv(1)  # until the client hangs up
                    break
                if tls_answer == b"S":
                    break


@pytest.mark.parametrize(
    ("query", "tls_answer", "error"),
    [
        ({}, b"N", "no password supplied"),
        ({"sslmode": "require"}, b"N", "server does not support SSL"),
        ({"sslmode": "bogus"}, b"N", "invalid sslmode value"),
        (
            {"sslmode": "verify-full", "sslrootcert": "/no/such/file"},
            b"S",
            "root certificate file",
        ),
    ],
)
def test_a_wrong_connection_setting_is_not_tried_again(
    empty_database, query, tls_answer, error
) -> None:
    """These come from libpq, not from the server, so they don't say FATAL."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        threading.Thread(
            target=_ask_for_a_password, args=(server, tls_answer), daemon=True
        ).start()
        wrong = empty_database.set(
            host="127.0.0.1", port=server.getsockname()[1], query=query
        )._replace(password=None)
        code, output = _finish(
            _start(
                wrong,
                *CONTAINER_UPGRADE,
                PGPASSWORD="",
                PGPASSFILE=os.devnull,
                MIGRATION_DEADLINE_SECONDS="20",
            )
        )
    assert code != 0 and error in output, output
    assert "FATAL" not in output
    assert "trying again" not in output and "no time left" not in output


def test_an_unknown_connection_error_is_tried_again(empty_database) -> None:
    port = _free_port()
    with _database_on(port, "", ""):  # hangs up without a word
        away = empty_database.set(host="127.0.0.1", port=port)
        code, output = _finish(_start(away, *CONTAINER_UPGRADE))
    assert code == 0, output
    assert "trying again" in output and "Running upgrade" in output


def test_waiting_for_another_container_has_its_own_timeout(
    empty_database, tmp_path
) -> None:
    """The table timeout must not apply while another container migrates."""
    # A table timeout far shorter than the wait below.
    ini = _quick_config(tmp_path)
    engine = create_engine(empty_database)
    waiting = text(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
        " AND database = (SELECT oid FROM pg_database"
        " WHERE datname = current_database())"
    )
    with engine.connect() as other:
        other.execute(text("SELECT pg_advisory_xact_lock(599599)"))
        run = _start(empty_database, "-c", ini, *CONTAINER_UPGRADE)
        deadline = time.monotonic() + 60
        while not other.scalar(waiting):
            assert run.poll() is None and time.monotonic() < deadline
            time.sleep(0.1)
        time.sleep(1)
        assert run.poll() is None, run.communicate()[0]  # still waiting
        other.rollback()
    code, output = _finish(run)
    assert code == 0, output
    assert "Trying again" not in output
    engine.dispose()


def test_an_older_image_needs_permission_on_a_newer_database(empty_database) -> None:
    code, output = _finish(_start(empty_database, *CONTAINER_UPGRADE))
    assert code == 0, output
    engine = create_engine(empty_database)
    with engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = 'newer'"))

    for value in ("", "false", "1"):  # only "true" allows it
        code, output = _finish(
            _start(empty_database, *CONTAINER_UPGRADE, ALLOW_UNKNOWN_DB_REVISION=value)
        )
        assert code != 0
        assert "set ALLOW_UNKNOWN_DB_REVISION=true" in output

    code, output = _finish(
        _start(empty_database, *CONTAINER_UPGRADE, ALLOW_UNKNOWN_DB_REVISION="true")
    )
    assert code == 0, output
    assert "WARN" in output and "at revision newer" in output
    assert "Running upgrade" not in output
    with engine.connect() as connection:
        version = connection.scalar(text("SELECT version_num FROM alembic_version"))
    engine.dispose()
    assert version == "newer"


def test_the_permission_changes_nothing_on_a_known_database(empty_database) -> None:
    run = _start(empty_database, *CONTAINER_UPGRADE, ALLOW_UNKNOWN_DB_REVISION="true")
    code, output = _finish(run)
    assert code == 0 and "Running upgrade" in output, output


def test_migration_database_url_is_used_when_set(empty_database) -> None:
    unreachable = empty_database.set(database="no_such_database")
    # A "%" in the URL must survive the ini file: %6D is "m".
    encoded = _plain(empty_database).replace("/migrate_", "/%6Digrate_")
    assert encoded != _plain(empty_database)
    run = _start(unreachable, "current", MIGRATION_DATABASE_URL=encoded)
    code, output = _finish(run)
    assert code == 0, output
    code, output = _finish(_start(unreachable, "current"))
    assert code != 0 and "no_such_database" in output


def test_migrations_started_together_all_succeed(empty_database) -> None:
    runs = [_start(empty_database, *CONTAINER_UPGRADE) for _ in range(3)]
    outputs = [run.communicate(timeout=120)[0] for run in runs]
    assert [run.returncode for run in runs] == [0, 0, 0], "\n".join(outputs)
    # One run did the work; the others waited and found nothing to do.
    assert sorted("Running upgrade" in output for output in outputs) == [
        False,
        False,
        True,
    ]
    engine = create_engine(empty_database)
    with engine.connect() as connection:
        versions = connection.execute(text("SELECT version_num FROM alembic_version"))
        assert len(versions.all()) == 1
    engine.dispose()
