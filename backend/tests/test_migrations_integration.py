"""Migrations can run from several starting containers at once (SCRUM-599)."""

import os
import subprocess
import sys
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


def test_migrations_started_together_all_succeed(empty_database) -> None:
    plain_url = empty_database.set(drivername="postgresql")
    env = os.environ | {
        "DATABASE_URL": plain_url.render_as_string(hide_password=False),
        "PYTHONPATH": str(BACKEND_DIR.parent),
    }
    runs = [
        subprocess.Popen(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND_DIR,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for _ in range(3)
    ]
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
