"""Migrations can run from several starting containers at once (SCRUM-599)."""

import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import time
import uuid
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


# As in the Dockerfile's CMD.
CONTAINER_UPGRADE = ("upgrade", "head")


def test_the_container_command_is_the_one_tested_here() -> None:
    dockerfile = (BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert ") alembic upgrade head || exit 1;;" in dockerfile


def _start_container_command(tmp_path, value: str | None) -> tuple[int, list[str], str]:
    """Run the image's CMD with stand-ins for alembic and uvicorn: the exit code,
    what ran, and the output."""
    shell = shutil.which("sh")
    if shell is None:
        pytest.skip("needs a POSIX shell")
    [line] = re.findall(
        r"^CMD (.+)$", (BACKEND_DIR / "Dockerfile").read_text(encoding="utf-8"), re.M
    )
    # Functions, not files on PATH, so this also runs in Git Bash on Windows.
    stand_ins = 'alembic() { echo "ran alembic"; }; server() { echo "ran server"; }; '
    script = json.loads(line)[2]
    assert script.count("exec uvicorn") == 1
    env = {k: v for k, v in os.environ.items() if k != "MIGRATE_ON_START"}
    if value is not None:
        env["MIGRATE_ON_START"] = value
    done = subprocess.run(
        [shell, "-c", stand_ins + script.replace("exec uvicorn", "server")],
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
        *[(v, 0, ["alembic", "server"]) for v in (None, "", "true", "TRUE", "1")],
        *[(v, 0, ["server"]) for v in ("false", "False", "FALSE", "0", "no", "off")],
        *[(v, 1, []) for v in ("flase", "2", " ")],
    ],
)
def test_migrate_on_start_values(tmp_path, value, code, ran) -> None:
    result, commands, error = _start_container_command(tmp_path, value)
    assert (result, commands) == (code, ran), error
    assert ("MIGRATE_ON_START must be" in error) == (code != 0)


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


def test_the_lock_wait_is_shorter_than_the_healthcheck_grace() -> None:
    compose = (BACKEND_DIR.parent / "docker-compose.yml").read_text(encoding="utf-8")
    env_py = (BACKEND_DIR / "alembic" / "env.py").read_text(encoding="utf-8")
    wait = re.search(r"\$\{MIGRATION_LOCK_TIMEOUT:-(\d+)s\}", compose)[1]
    grace = re.search(r"start_period: (\d+)s", compose)[1]
    assert f'"MIGRATION_LOCK_TIMEOUT") or "{wait}s"' in env_py
    # Our turn, then every attempt at a busy table and the pauses between them.
    attempts = int(re.search(r"^UPGRADE_ATTEMPTS = (\d+)", env_py, re.M)[1])
    pause = int(re.search(r"^RETRY_WAIT_SECONDS = (\d+)", env_py, re.M)[1])
    lock = int(re.search(r'^TABLE_LOCK_TIMEOUT = "(\d+)s"', env_py, re.M)[1])
    assert int(wait) + attempts * (lock + pause) < int(grace)


def test_a_container_gives_up_after_the_lock_timeout(empty_database) -> None:
    engine = create_engine(empty_database)
    with engine.connect() as other:
        other.execute(text("SELECT pg_advisory_xact_lock(599599)"))
        run = _start(empty_database, *CONTAINER_UPGRADE, MIGRATION_LOCK_TIMEOUT="300ms")
        code, output = _finish(run)
        other.rollback()
    engine.dispose()
    assert code != 0 and "LockNotAvailable" in output


def _quick_config(folder: Path) -> str:
    """The same env.py with much shorter waits; returns the path of its ini."""
    shutil.copytree(BACKEND_DIR / "alembic", folder / "alembic")
    env_py = folder / "alembic" / "env.py"
    source = env_py.read_text(encoding="utf-8")
    for old, new in (
        ('TABLE_LOCK_TIMEOUT = "5s"', 'TABLE_LOCK_TIMEOUT = "200ms"'),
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
        lines = []
        for line in run.stdout:
            lines.append(line)
            if "Trying again" in line:
                break
        other.rollback()
    code, output = _finish(run)
    assert code == 0, "".join(lines) + output
    assert "Trying again" in lines[-1]
    engine.dispose()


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
