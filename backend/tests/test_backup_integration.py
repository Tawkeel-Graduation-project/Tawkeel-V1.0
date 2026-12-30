"""Encrypted backups and the restore (SCRUM-518), with the real pg_dump,
pg_restore and age against PostgreSQL. Every test works on databases this file
creates and drops."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from services.audit.actions import AuditAction
from services.audit.service import log_event
from services.lawyers.profile import set_verified
from services.lawyers.verification_purge import purge_verification_documents
from services.legal.consent import record_consent
from services.llm.redaction.crypto import open_value, seal_value
from services.requests.states import RequestStatus
from services.security import deletion_list
from services.security.deletion import delete_user_personal_data
from services.security.verification_storage import EncryptedVerificationStore
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.models import (
    AuditEvent,
    Case,
    Consent,
    LawyerProfile,
    LegalChunk,
    RedactionPlaceholder,
    Request,
    User,
)
from app.db.vector_store import search_legal_chunks
from scripts import backup_database, restore_database
from scripts import deletion_list as deletion_list_script
from scripts.backup_database import BackupError, run_backup
from scripts.check_secrets import scan_text
from scripts.restore_database import restore

test_db_url = os.environ.get("TEST_DATABASE_URL")
TOOLS = ("pg_dump", "pg_restore", "age", "age-keygen")


def _pg_dump_major() -> int | None:
    if not all(shutil.which(tool) for tool in TOOLS):
        return None
    out = subprocess.run(["pg_dump", "--version"], capture_output=True, text=True)
    return backup_database.major_version(out.stdout)


if not test_db_url or _pg_dump_major() != 17:
    reason = "needs TEST_DATABASE_URL, age, and pg_dump/pg_restore 17 on the PATH"
    if os.environ.get("CI"):
        pytest.fail(reason, pytrace=False)
    pytest.skip(reason, allow_module_level=True)

from test_analytics_integration import (  # noqa: E402
    JOURNEY,
    counts,
    delete_guest,
    journey,
    serve,
)

BACKEND = Path(__file__).resolve().parents[1]
SECRET_TEXT = "client admitted to forging the contract"
CLIENT_EMAIL = "backup-client@example.com"
NATIONAL_ID = "29001011234567"
KINDS = ("bar_card", "id_front", "id_back", "selfie")
NOW = datetime.now(UTC).replace(microsecond=0)


def _png(kind: str) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + kind.encode() * 50


def _url(name: str) -> str:
    return test_db_url.rsplit("/", 1)[0] + "/" + name


def _engine(name: str):
    return create_engine(
        _url(name).replace("postgresql://", "postgresql+psycopg://", 1),
        connect_args={"options": "-c timezone=UTC"},
    )


def _admin(sql: str) -> None:
    engine = _engine(test_db_url.rsplit("/", 1)[1])
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text(sql))
    engine.dispose()


@pytest.fixture(scope="module")
def databases():
    """Creates databases with unique names and drops exactly those."""
    created: list[str] = []

    def create(template: str = "template0") -> str:
        name = f"tawkeel_backup_{uuid.uuid4().hex[:12]}"
        _admin(f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
        created.append(name)
        return name

    yield create
    for name in created:
        _admin(f'DROP DATABASE "{name}" WITH (FORCE)')


def _lawyer(db: Session, status: str, store) -> LawyerProfile:
    user = User(
        role="lawyer",
        email=f"{uuid.uuid4().hex[:10]}@example.com",
        password_hash="x",
        full_name="محمد علي",
    )
    db.add(user)
    db.flush()
    profile = LawyerProfile(
        user_id=user.id,
        niches=["labor"],
        city="طنطا",
        fee_min=500,
        fee_max=1500,
        years_experience=7,
        bio="محامٍ عمالي",
        bar_card_number="BAR-1",
        verified=status == "approved",
        verification_status=status,
        rejection_reason_code="other" if status == "rejected" else None,
        decided_at=NOW - timedelta(days=13) if status == "rejected" else None,
        submitted_at=NOW - timedelta(days=20),
    )
    db.add(profile)
    db.flush()
    if status != "approved":
        for kind in KINDS:
            path = store.save(profile.id, kind, _png(kind))
            old = (NOW - timedelta(days=20)).timestamp()
            os.utime(path, (old, old))
    return profile


@pytest.fixture(scope="module")
def seeded(databases, tmp_path_factory):
    """A migrated database with data and images; tests get copies of it."""
    name = databases()
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND,
        env={**os.environ, "DATABASE_URL": _url(name)},
        check=True,
        capture_output=True,
    )
    images = tmp_path_factory.mktemp("seed") / "images"
    images.mkdir()
    store = EncryptedVerificationStore(images)
    engine = _engine(name)
    ids = {}
    with Session(engine) as db:
        client = User(
            role="client",
            email=CLIENT_EMAIL,
            password_hash="x",
            full_name="سارة أحمد",
        )
        admin = User(role="admin", email="backup-admin@example.com", password_hash="x")
        db.add_all([client, admin])
        db.flush()
        record_consent(db, client.id, "terms", None)
        for status in ("pending", "rejected", "approved"):
            profile = _lawyer(db, status, store)
            ids[status], ids[f"{status}_user"] = profile.id, profile.user_id
        request = Request(
            client_id=client.id,
            lawyer_id=ids["approved"],
            status=RequestStatus.ACCEPTED.value,
        )
        db.add(request)
        db.flush()
        case = Case(request_id=request.id, lawyer_id=ids["approved"], notes=SECRET_TEXT)
        db.add(case)
        db.flush()
        log_event(
            db,
            actor_id=client.id,
            action=AuditAction.REQUEST_CREATED,
            request_id=request.id,
            after={"status": "sent"},
        )
        db.add(
            RedactionPlaceholder(
                scope_type="case",
                scope_id=case.id,
                entity_type="NATIONAL_ID",
                placeholder="[NATIONAL_ID_1]",
                original_value=seal_value(NATIONAL_ID),
                lookup_key="k" * 64,
            )
        )
        for i in range(3):
            vector = [0.0] * 1024
            vector[i] = 1.0
            db.add(
                LegalChunk(
                    source_type="law",
                    source_name="قانون العمل",
                    article_number=str(i),
                    text=f"مادة {i}",
                    embedding=vector,
                )
            )
        ids["client"], ids["admin"] = client.id, admin.id
        db.commit()
    engine.dispose()
    return name, images, ids


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    folder = tmp_path_factory.mktemp("keys")
    result = {}
    for name in ("right", "wrong"):
        path = folder / f"{name}.key"
        subprocess.run(
            ["age-keygen", "-o", path], check=True, capture_output=True, text=True
        )
        public = subprocess.run(
            ["age-keygen", "-y", path], check=True, capture_output=True, text=True
        )
        result[name] = (path, public.stdout.strip())
    return result


class Site:
    """One "server": a database, an image folder and its settings."""

    def __init__(self, database: str, images: Path, backups: Path, public_key: str):
        self.images = images
        self.backups = backups
        self.engine = _engine(database)
        self.store = EncryptedVerificationStore(images)
        self.settings = get_settings().model_copy(
            update={
                "database_url": _url(database),
                "verification_storage_dir": str(images),
                "backup_dir": backups,
                "backup_public_key": public_key,
                "backup_retention_days": 14,
            }
        )

    def session(self) -> Session:
        return Session(self.engine)

    def tables(self) -> int:
        with self.engine.connect() as conn:
            return conn.scalar(
                text(
                    "SELECT count(*) FROM information_schema.tables "
                    "WHERE table_schema = 'public'"
                )
            )


def _source(database: str, images: Path, keys, folder: Path) -> Site:
    shutil.copytree(images, folder / "images")
    (folder / "backups").mkdir()
    return Site(database, folder / "images", folder / "backups", keys["right"][1])


@pytest.fixture
def source(seeded, keys, tmp_path):
    """The seeded database itself, for tests that only read it."""
    site = _source(*seeded[:2], keys, tmp_path)
    yield site
    site.engine.dispose()


@pytest.fixture
def live(seeded, databases, keys, tmp_path):
    """Its own copy, for tests that change it."""
    site = _source(databases(seeded[0]), seeded[1], keys, tmp_path)
    yield site
    site.engine.dispose()


@pytest.fixture
def target(databases, tmp_path):
    site = Site(databases(), tmp_path / "new_images", tmp_path / "unused", "")
    site.images.mkdir()
    yield site
    site.engine.dispose()


@pytest.fixture(scope="module")
def shared_empty(databases):
    return databases()


@pytest.fixture
def untouched(shared_empty, tmp_path):
    """An empty target, for restores that must change nothing."""
    site = Site(shared_empty, tmp_path / "new_images", tmp_path / "unused", "")
    site.images.mkdir()
    yield site
    assert site.tables() == 0
    assert list(site.images.rglob("*.enc")) == []
    site.engine.dispose()


@pytest.fixture
def ids(seeded):
    return seeded[2]


def _tool(monkeypatch, folder: Path, name: str, body: str) -> None:
    """Put a fake ``name`` first on the PATH; ``$REAL`` runs the real one."""
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text(f'#!/bin/sh\nREAL="{shutil.which(name)}"\n{body}\n')
    path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:{os.environ['PATH']}")


def _names(site: Site) -> list[str]:
    return sorted(p.name for p in site.backups.iterdir() if p.is_dir())


def _backup(site: Site, now: datetime | None = None) -> Path:
    return site.backups / run_backup(site.settings, now=now)["backup"]


def _resum(backup: Path) -> None:
    """Make the checksums match again after a test edits a file."""
    lines = [
        f"{hashlib.sha256((backup / n).read_bytes()).hexdigest()}  {n}\n"
        for n in ("database.dump.age", "images.tar.age", "manifest.json")
    ]
    (backup / "SHA256SUMS").write_text("".join(lines))


def _restore(site: Site, backup: Path, keys, key: str = "right", deletions=None):
    return restore(
        site.settings,
        backup,
        identity=keys[key][0],
        deletions=deletions or backup.parent / "deletions.json",
    )


# --- backup -----


def test_a_backup_is_complete_private_and_encrypted(source, ids) -> None:
    (source.images / str(ids["pending"]) / "selfie.tmp").write_bytes(b"half")
    (source.images / "notes.txt").write_bytes(b"not ours")
    summary = run_backup(source.settings)
    assert _names(source) == [summary["backup"]]
    backup = source.backups / summary["backup"]
    files = sorted(p.name for p in backup.iterdir())
    assert files == [
        "SHA256SUMS",
        "database.dump.age",
        "images.tar.age",
        "manifest.json",
    ]
    assert stat.S_IMODE(backup.stat().st_mode) == 0o700
    everything = b""
    for path in [*backup.iterdir(), source.backups / "deletions.json"]:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path.name
        everything += path.read_bytes()
    for name in ("database.dump.age", "images.tar.age"):
        assert (backup / name).read_bytes().startswith(b"age-encryption.org/v1")
    for plain in (CLIENT_EMAIL, SECRET_TEXT, "example.com", "PGDMP", "bar_card"):
        assert plain.encode() not in everything
    # Anyone can check it with standard tools, without the private key.
    check = subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=backup)
    assert check.returncode == 0
    manifest = json.loads((backup / "manifest.json").read_text())
    assert manifest["postgres"] == 17
    assert manifest["tables"]["legal_chunks"] == 3
    assert summary["images"] == manifest["images"] == 8


def test_the_password_is_never_an_argument_or_printed(
    source, tmp_path, monkeypatch, capfd
) -> None:
    log = tmp_path / "args"
    _tool(monkeypatch, tmp_path / "bin", "pg_dump", f'echo "$@" >> {log}\n$REAL "$@"')
    monkeypatch.setattr(backup_database, "get_settings", lambda: source.settings)
    assert backup_database.main([]) == 0
    out = capfd.readouterr()
    password = test_db_url.split("://")[1].split("@")[0].split(":")[1]
    assert "--snapshot" in log.read_text()
    for shown in (log.read_text(), out.out, out.err):
        assert password not in shown


def test_the_dump_and_the_row_counts_are_from_the_same_moment(
    live, target, keys, tmp_path, monkeypatch
) -> None:
    """Rows added while the backup runs are in neither the dump nor the counts."""
    (tmp_path / "late.py").write_text(
        "import psycopg\n"
        f"with psycopg.connect({live.settings.database_url!r}) as conn:\n"
        '    conn.execute("INSERT INTO legal_chunks (id, source_type, source_name, '
        "text) VALUES (gen_random_uuid(), 'law', 'x', 'x')\")\n"
    )
    late = f"{sys.executable} {tmp_path / 'late.py'} || exit 9"
    # pg_dump runs twice: its version check (before the counts) and the dump.
    _tool(monkeypatch, tmp_path / "bin", "pg_dump", f'{late}\n$REAL "$@"')
    backup = _backup(live)
    with live.session() as db:
        assert db.scalar(select(func.count()).select_from(LegalChunk)) == 5
    _restore(target, backup, keys)
    with target.session() as db:
        assert db.scalar(select(func.count()).select_from(LegalChunk)) == 3


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"backup_dir": None}, "BACKUP_DIR"),
        ({"backup_dir": Path("/nonexistent/backups")}, "BACKUP_DIR"),
        ({"backup_public_key": None}, "BACKUP_PUBLIC_KEY"),
        ({"backup_public_key": "AGE-SECRET-KEY-1ABC"}, "BACKUP_PUBLIC_KEY"),
        ({"verification_storage_dir": "/nonexistent/images"}, "does not exist"),
    ],
)
def test_wrong_settings_are_refused(source, change, message) -> None:
    settings = source.settings.model_copy(update=change)
    with pytest.raises(BackupError, match=message) as error:
        run_backup(settings)
    assert "ABC" not in str(error.value)  # a pasted private key is not repeated
    assert _names(source) == []


def test_an_empty_backup_dir_is_unset_not_the_current_folder(monkeypatch) -> None:
    monkeypatch.setenv("BACKUP_DIR", "")
    assert Settings().backup_dir is None


def test_an_unreadable_database_url_does_not_show_the_password(source) -> None:
    settings = source.settings.model_copy(
        update={"database_url": "postgres+x://u:hunter22@h/db"}
    )
    with pytest.raises(BackupError) as error:
        run_backup(settings)
    assert "hunter22" not in str(error.value)
    assert error.value.__cause__ is None and error.value.__suppress_context__


def test_an_empty_image_folder_with_pending_lawyers_is_refused(source) -> None:
    """The image volume isn't mounted: the backup would silently miss it."""
    shutil.rmtree(source.images)
    source.images.mkdir()
    with pytest.raises(BackupError, match="VERIFICATION_STORAGE_DIR"):
        run_backup(source.settings)


def test_an_image_purged_during_the_backup_is_skipped(source, ids, monkeypatch):
    real = EncryptedVerificationStore.stored_files

    def and_then_purged(self):
        files = real(self)
        self.purge_profile(ids["rejected"])
        return files

    monkeypatch.setattr(EncryptedVerificationStore, "stored_files", and_then_purged)
    assert run_backup(source.settings)["images"] == 4


def test_a_pg_dump_of_another_version_is_refused(source, tmp_path, monkeypatch):
    _tool(monkeypatch, tmp_path / "bin", "pg_dump", "echo 'pg_dump (PostgreSQL) 16.4'")
    with pytest.raises(BackupError, match="16.*17"):
        run_backup(source.settings)
    assert _names(source) == []


FAILURES = {
    "pg_dump stops half way": (
        "pg_dump",
        'case "$1" in --version) $REAL "$@" ;; '
        '*) $REAL "$@" | head -c 5000; exit 1 ;; esac',
    ),
    "age fails": ("age", "head -c 5000; exit 1"),
    "age stops reading": ("age", "head -c 10 >/dev/null; exit 1"),
    "age is missing": ("age", "exit 127"),
}


@pytest.mark.parametrize("failure", FAILURES)
def test_a_failed_backup_leaves_nothing_and_deletes_nothing(
    source, tmp_path, monkeypatch, capsys, failure
) -> None:
    old = source.backups / "tawkeel-20200101T000000Z"
    old.mkdir()
    reported = []
    monkeypatch.setattr("app.core.error_tracking.report_error", reported.append)
    monkeypatch.setattr(backup_database, "get_settings", lambda: source.settings)
    _tool(monkeypatch, tmp_path / "bin", *FAILURES[failure])

    assert backup_database.main([]) == 1

    assert _names(source) == [old.name]
    assert [type(e) for e in reported] == [BackupError]
    out = capsys.readouterr()
    assert out.out == "" and "ERROR" in out.err


def test_a_killed_backup_never_looks_valid_and_the_next_one_cleans_up(
    source, tmp_path, monkeypatch
) -> None:
    _tool(
        monkeypatch,
        tmp_path / "bin",
        "pg_dump",
        'case "$1" in --version) $REAL "$@" ;; *) $REAL "$@"; sleep 30 ;; esac',
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "scripts.backup_database"],
        cwd=BACKEND,
        env={
            **os.environ,
            "DATABASE_URL": source.settings.database_url,
            "VERIFICATION_STORAGE_DIR": str(source.images),
            "BACKUP_DIR": str(source.backups),
            "BACKUP_PUBLIC_KEY": source.settings.backup_public_key,
        },
        start_new_session=True,
    )
    for _ in range(200):
        if list(source.backups.glob("*/database.dump.age")):
            break
        time.sleep(0.05)
    os.killpg(process.pid, signal.SIGKILL)
    process.wait()
    (left,) = _names(source)
    assert not left.startswith("tawkeel-")
    monkeypatch.undo()
    summary = run_backup(source.settings)
    assert _names(source) == [summary["backup"]]


def test_two_backups_cannot_run_at_once(source) -> None:
    (source.backups / ".partial-other").mkdir()  # the running one's work
    with (source.backups / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(BackupError, match="already running"):
            run_backup(source.settings)
    assert _names(source) == [".partial-other"]
    run_backup(source.settings)  # released: works again


def test_the_secret_scan_finds_a_committed_private_key(keys) -> None:
    path, public = keys["right"]
    assert scan_text("notes.md", path.read_text()) != []
    assert scan_text("notes.md", f"BACKUP_PUBLIC_KEY={public}") == []


# --- retention -----


def _old(site: Site, days: int) -> str:
    name = f"tawkeel-{NOW - timedelta(days=days):%Y%m%dT%H%M%SZ}"
    (site.backups / name).mkdir()
    (site.backups / name / "database.dump.age").write_bytes(b"x")
    return name


def test_only_backups_past_the_retention_are_deleted(source) -> None:
    kept = [_old(source, 1), _old(source, 14)]
    gone = [_old(source, 15), _old(source, 400)]
    other = source.backups / "tawkeel-notes"
    other.mkdir()
    (source.backups / "tawkeel-20200101T000000Z.txt").write_text("keep")
    summary = run_backup(source.settings, now=NOW)
    assert summary["deleted_old"] == 2
    assert _names(source) == sorted([*kept, other.name, summary["backup"]])
    assert not set(gone) & set(_names(source))
    assert (source.backups / "tawkeel-20200101T000000Z.txt").exists()


def test_the_retention_is_configurable(source) -> None:
    kept, _ = _old(source, 2), _old(source, 4)
    settings = source.settings.model_copy(update={"backup_retention_days": 3})
    summary = run_backup(settings, now=NOW)
    assert _names(source) == sorted([kept, summary["backup"]])
    assert get_settings().backup_retention_days == 14
    with pytest.raises(ValidationError):  # 0 would delete the new one too
        Settings(backup_retention_days=0)


def test_the_new_backup_stays_even_if_the_clock_is_wrong(source) -> None:
    """The clock is years behind: newer names exist, nothing is deleted."""
    kept = _old(source, 1)
    summary = run_backup(source.settings, now=NOW - timedelta(days=3000))
    assert _names(source) == sorted([kept, summary["backup"]])


# --- restore -----

SCHEMA = {
    "constraints": "SELECT conrelid::regclass::text, conname, "
    "pg_get_constraintdef(oid) FROM pg_constraint "
    "WHERE connamespace = 'public'::regnamespace",
    "indexes": "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname='public'",
    "triggers": "SELECT tgname, pg_get_triggerdef(oid) FROM pg_trigger "
    "WHERE NOT tgisinternal",
    "columns": "SELECT table_name, column_name, data_type, is_nullable, "
    "column_default FROM information_schema.columns WHERE table_schema='public'",
    "alembic": "SELECT version_num FROM alembic_version",
}


def _schema(site: Site) -> dict:
    # A dump and restore moves the casts of "x IN (...)" checks around, with the
    # same meaning: compare them without casts and brackets.
    casts = re.compile(r"[()]|::text(\[\])?|::character varying")
    with site.engine.connect() as conn:
        return {
            name: sorted(
                casts.sub("", repr(tuple(row))) for row in conn.execute(text(sql))
            )
            for name, sql in SCHEMA.items()
        }


def test_a_restore_brings_everything_back(source, target, keys, ids) -> None:
    backup = _backup(source)
    summary = _restore(target, backup, keys)

    schema = _schema(target)
    assert schema == _schema(source)
    assert all(schema.values())  # nothing is compared as empty
    manifest = json.loads((backup / "manifest.json").read_text())
    assert summary["rows"] == sum(manifest["tables"].values())
    assert summary["images"] == 8
    with target.session() as db:
        client = db.get(User, ids["client"])
        assert (client.email, client.full_name) == (CLIENT_EMAIL, "سارة أحمد")
        assert db.scalar(select(Case.notes)) == SECRET_TEXT
        sealed = db.scalar(select(RedactionPlaceholder.original_value))
        assert NATIONAL_ID not in sealed and open_value(sealed) == NATIONAL_ID
        assert db.scalar(select(func.count()).select_from(Consent)) == 1
        query = [0.0] * 1024
        query[2] = 1.0
        ((chunk, distance),) = search_legal_chunks(db, query, limit=1)
        assert (chunk.text, distance) == ("مادة 2", 0.0)
        with pytest.raises(DBAPIError, match="append-only"):  # the trigger works
            db.execute(text("UPDATE consents SET type = 'privacy'"))
    for status in ("pending", "rejected"):
        for kind in KINDS:
            assert target.store.load(ids[status], kind) == _png(kind)
    modes = {stat.S_IMODE(p.stat().st_mode) for p in target.images.rglob("*.enc")}
    assert modes == {0o600}


def test_a_database_that_is_not_empty_is_never_touched(live, keys, tmp_path) -> None:
    backup = _backup(live)
    with live.session() as db:
        db.execute(text("UPDATE cases SET notes = 'newer'"))
        db.commit()
    same = Site(live.engine.url.database, tmp_path / "other", live.backups, "")
    with pytest.raises(BackupError, match="not empty"):
        _restore(same, backup, keys)
    with live.session() as db:
        assert db.scalar(select(Case.notes)) == "newer"
    assert not same.images.exists()


def test_one_leftover_object_is_enough_to_refuse(source, untouched, keys) -> None:
    backup = _backup(source)
    for create, drop in (
        ("CREATE TABLE lonely (id int)", "DROP TABLE lonely"),
        (
            "CREATE SCHEMA other; CREATE TABLE other.lonely (id int)",
            "DROP SCHEMA other CASCADE",
        ),
        ("CREATE SEQUENCE lonely", "DROP SEQUENCE lonely"),
        (
            "CREATE FUNCTION lonely() RETURNS int LANGUAGE sql AS 'SELECT 1'",
            "DROP FUNCTION lonely",
        ),
        ("CREATE TYPE lonely AS ENUM ('a')", "DROP TYPE lonely"),
    ):
        with untouched.engine.begin() as conn:
            conn.execute(text(create))
        with pytest.raises(BackupError, match="not empty"):
            _restore(untouched, backup, keys)
        with untouched.engine.begin() as conn:
            conn.execute(text(drop))


def test_an_extension_alone_counts_as_empty(source, target, keys) -> None:
    backup = _backup(source)
    with target.engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION vector"))
    assert _restore(target, backup, keys)["images"] == 8


def test_an_image_folder_in_use_is_refused(source, target, keys, ids) -> None:
    backup = _backup(source)
    path = target.store.save(ids["pending"], "selfie", _png("live"))
    with pytest.raises(BackupError, match="VERIFICATION_STORAGE_DIR"):
        _restore(target, backup, keys)
    assert path.exists() and target.tables() == 0


@pytest.mark.parametrize(
    "name", ["database.dump.age", "images.tar.age", "manifest.json", "SHA256SUMS"]
)
@pytest.mark.parametrize("damage", ["changed", "cut", "missing"])
def test_a_damaged_backup_is_refused_before_anything_is_written(
    source, untouched, keys, name, damage
) -> None:
    backup = _backup(source)
    path = backup / name
    data = path.read_bytes()
    if damage == "missing":
        path.unlink()
    elif damage == "cut":
        path.write_bytes(data[: len(data) // 2])
    else:
        path.write_bytes(data[:40] + bytes([data[40] ^ 1]) + data[41:])
    with pytest.raises(BackupError, match="damaged|missing"):
        _restore(untouched, backup, keys)
    assert untouched.tables() == 0 and list(untouched.images.iterdir()) == []


@pytest.mark.parametrize("key", ["wrong", "not a key"])
def test_the_wrong_key_is_reported_and_changes_nothing(
    source, untouched, keys, tmp_path, key
) -> None:
    (tmp_path / "bad").write_text("hello")
    backup = _backup(source)
    with pytest.raises(BackupError, match="private key"):
        _restore(untouched, backup, {**keys, "not a key": (tmp_path / "bad", "")}, key)
    assert untouched.tables() == 0 and list(untouched.images.iterdir()) == []


def test_another_postgresql_version_is_refused(source, untouched, keys) -> None:
    backup = _backup(source)
    manifest = json.loads((backup / "manifest.json").read_text())
    (backup / "manifest.json").write_text(json.dumps({**manifest, "postgres": 16}))
    _resum(backup)
    with pytest.raises(BackupError, match="PostgreSQL 16.*17"):
        _restore(untouched, backup, keys)
    assert untouched.tables() == 0


def test_a_restore_that_fails_half_way_leaves_the_target_empty(
    source, target, keys, tmp_path, monkeypatch
) -> None:
    backup = _backup(source)
    _tool(
        monkeypatch,
        tmp_path / "bin",
        "pg_restore",
        # Fails on the triggers, after the tables and their rows went in.
        "LC_ALL=C sed 's/CREATE TRIGGER/CREATE TRIGGXX/' | $REAL \"$@\"",
    )
    with pytest.raises(BackupError, match="pg_restore"):
        _restore(target, backup, keys)
    assert target.tables() == 0 and list(target.images.iterdir()) == []
    monkeypatch.undo()
    assert _restore(target, backup, keys)["images"] == 8  # and can be tried again


def test_another_migration_than_the_backups_is_noticed(source, target, keys) -> None:
    backup = _backup(source)
    manifest = json.loads((backup / "manifest.json").read_text())
    (backup / "manifest.json").write_text(json.dumps({**manifest, "alembic": "x"}))
    _resum(backup)
    with pytest.raises(BackupError, match="alembic_version"):
        _restore(target, backup, keys)


def test_missing_rows_are_noticed(source, target, keys) -> None:
    """pg_restore can accept a cut dump without an error, so the counts taken
    with the backup decide."""
    backup = _backup(source)
    manifest = json.loads((backup / "manifest.json").read_text())
    manifest["tables"]["legal_chunks"] += 1
    (backup / "manifest.json").write_text(json.dumps(manifest))
    _resum(backup)
    with pytest.raises(BackupError, match="legal_chunks"):
        _restore(target, backup, keys)


def test_an_unfinished_backup_cannot_be_restored(source, untouched, keys) -> None:
    backup = _backup(source)
    partial = backup.rename(backup.with_name(".partial-x"))
    with pytest.raises(BackupError, match="not a finished backup"):
        _restore(untouched, partial, keys)


# --- deletions after the backup -----


def _save_list(site: Site) -> dict:
    with site.session() as db:
        return deletion_list.save_deletion_list(db, site.backups / "deletions.json")


def test_deleted_data_does_not_come_back(live, target, keys, ids) -> None:
    backup = _backup(live)
    # After the backup: the client deletes their data, then the lawyer whose
    # case was theirs; the pending lawyer is approved; the rejected one expires.
    with live.session() as db:
        delete_user_personal_data(db, user_id=ids["client"])
        db.commit()
        delete_user_personal_data(db, user_id=ids["approved_user"])
        db.commit()
        deleted_at = db.get(User, ids["client"]).deleted_at
        set_verified(db, ids["pending"], True, actor_id=ids["admin"])
        db.commit()
        live.store.purge_profile(ids["pending"])
        purge_verification_documents(
            db, live.store, now=NOW + timedelta(days=2), retention_days=14
        )
        newcomer = User(role="client", email="new@example.com", password_hash="x")
        db.add(newcomer)
        db.flush()
        delete_user_personal_data(db, user_id=newcomer.id)
        db.commit()
    _save_list(live)

    summary = _restore(target, backup, keys)

    assert summary["users_deleted"] == 2
    assert summary["users_not_in_backup"] == 1
    assert summary["images_deleted"] == 8
    assert summary["pending_without_images"] == 1
    with target.session() as db:
        client = db.get(User, ids["client"])
        assert client.email.endswith("@deleted.invalid") and client.full_name is None
        assert client.deleted_at == deleted_at
        assert db.scalar(select(func.count()).select_from(Case)) == 0
        assert db.scalar(select(func.count()).select_from(RedactionPlaceholder)) == 0
        assert db.get(User, ids["approved_user"]).deleted_at is not None
        purged = db.scalars(
            select(AuditEvent.after).where(
                AuditEvent.action == AuditAction.VERIFICATION_DOCUMENTS_PURGED
            )
        ).all()
        assert {p["lawyer_profile_id"] for p in purged} == {
            str(ids["pending"]),
            str(ids["rejected"]),
        }
    assert list(target.images.rglob("*.enc")) == []


def test_the_analytics_counts_survive_a_restore(live, target, keys) -> None:
    """SCRUM-603: the same counts after a backup, deletions and a restore."""
    with serve(live.engine, live.images) as api:
        guest, client, _ = journey(api)
        before = counts(live.engine)
        # The seeded accounts and request are counted too.
        assert all(before[key] >= times for key, times in JOURNEY.items())
        backup = _backup(live)
        api.delete_my_data(client)
    _save_list(live)

    assert _restore(target, backup, keys)["users_deleted"] == 1
    assert counts(target.engine) == before
    delete_guest(target.engine, guest)  # the cleanup, once it runs again
    assert counts(target.engine) == before


def test_a_deleted_lawyers_images_go_too(live, target, keys, ids) -> None:
    backup = _backup(live)
    with live.session() as db:
        delete_user_personal_data(db, user_id=ids["pending_user"])
        db.commit()
    _save_list(live)
    assert _restore(target, backup, keys)["images_deleted"] == 4
    assert not any(target.store.present(ids["pending"]).values())
    assert all(target.store.present(ids["rejected"]).values())


def test_images_uploaded_after_a_purge_are_kept(live, target, keys, ids) -> None:
    """Purged, uploaded again, then backed up: those are the new images."""
    with live.session() as db:
        purge_verification_documents(
            db, live.store, now=NOW + timedelta(days=2), retention_days=14
        )
    time.sleep(0.05)
    for kind in KINDS:
        live.store.save(ids["rejected"], kind, _png("new" + kind))
    backup = _backup(live)
    assert (
        str(ids["rejected"])
        in json.loads((live.backups / "deletions.json").read_text())["images"]
    )
    assert _restore(target, backup, keys)["images_deleted"] == 0
    assert target.store.load(ids["rejected"], "selfie") == _png("newselfie")


def test_a_deletion_that_is_refused_stops_the_restore_loudly(
    source, target, keys, ids
) -> None:
    """The lawyer's case is open in the backup, so the rules refuse: a person
    must decide, and the images still go."""
    backup = _backup(source)
    listed = {
        "users": {str(ids["approved_user"]): NOW.isoformat()},
        "images": {str(ids["pending"]): NOW.isoformat()},
    }
    path = source.backups / "deletions.json"
    path.write_text(json.dumps(listed))
    with pytest.raises(BackupError, match=str(ids["approved_user"])):
        _restore(target, backup, keys)
    assert not any(target.store.present(ids["pending"]).values())


def test_deletions_that_cannot_be_applied_stop_the_restore_loudly(
    live, target, keys, ids
) -> None:
    """The backup is from an older schema than this code."""
    with live.engine.begin() as conn:
        conn.execute(text("ALTER TABLE users DROP COLUMN phone"))
    backup = _backup(live)
    listed = {"users": {str(ids["client"]): NOW.isoformat()}, "images": {}}
    (live.backups / "deletions.json").write_text(json.dumps(listed))
    with pytest.raises(BackupError, match="NOT applied.*ProgrammingError") as error:
        _restore(target, backup, keys)
    assert CLIENT_EMAIL not in str(error.value)


@pytest.mark.parametrize("content", [None, "", "{}", '{"users": [], "images": {}}'])
def test_a_missing_or_unreadable_deletion_list_stops_the_restore_first(
    source, untouched, keys, content
) -> None:
    backup = _backup(source)
    path = source.backups / "deletions.json"
    path.unlink() if content is None else path.write_text(content)
    with pytest.raises(BackupError, match="deletion list"):
        _restore(untouched, backup, keys)
    assert untouched.tables() == 0


def test_the_deletion_list_holds_ids_and_times_only_and_never_shrinks(
    live, ids
) -> None:
    path = live.backups / "deletions.json"
    earlier = {
        "users": {str(uuid.uuid4()): "2026-01-01T00:00:00+00:00"},
        "images": {str(ids["pending"]): "2020-01-01T00:00:00+00:00"},
    }
    path.write_text(json.dumps(earlier))
    with live.session() as db:
        delete_user_personal_data(db, user_id=ids["client"])
        db.commit()
        set_verified(db, ids["pending"], True, actor_id=ids["admin"])
        set_verified(db, ids["approved"], False, actor_id=ids["admin"])
        log_event(  # an orphan purge keeps the uploads: not a deletion
            db,
            actor_id=ids["admin"],
            action=AuditAction.VERIFICATION_DOCUMENTS_PURGED,
            after={"lawyer_profile_id": str(ids["rejected"]), "reason": "orphan"},
        )
        db.commit()
    counts = _save_list(live)
    saved = json.loads(path.read_text())
    assert counts == {"users": 2, "images": 2}
    assert set(saved) == {"users", "images"}
    assert set(saved["users"]) == {*earlier["users"], str(ids["client"])}
    assert set(saved["images"]) == {str(ids["pending"]), str(ids["approved"])}
    for at in saved["images"].values():  # the latest purge wins
        assert datetime.fromisoformat(at) > NOW - timedelta(minutes=5)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert _save_list(live) == counts


def test_a_damaged_deletion_list_is_not_overwritten(source) -> None:
    path = source.backups / "deletions.json"
    path.write_text("{broken")
    with pytest.raises(deletion_list.DeletionListError):
        _save_list(source)
    assert path.read_text() == "{broken"


def test_a_good_backup_is_kept_if_the_deletion_list_fails(source) -> None:
    (source.backups / "deletions.json").write_text("{broken")
    old = _old(source, 400)
    with pytest.raises(BackupError, match="backup itself is good.*deletion list"):
        run_backup(source.settings)
    assert len(_names(source)) == 2 and old in _names(source)


def test_the_deletion_list_script_saves_and_reapplies(
    live, ids, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(deletion_list_script, "get_settings", lambda: live.settings)
    assert deletion_list_script.main(["save"]) == 0
    assert json.loads(capsys.readouterr().out) == {"images": 0, "users": 0}
    listed = {"users": {str(ids["client"]): NOW.isoformat()}, "images": {}}
    (live.backups / "deletions.json").write_text(json.dumps(listed))
    for expected in (1, 0):  # running it again is harmless
        assert deletion_list_script.main(["reapply"]) == 0
        assert json.loads(capsys.readouterr().out)["users_deleted"] == expected
    listed = {"users": {str(ids["approved_user"]): NOW.isoformat()}, "images": {}}
    with live.session() as db:  # a lawyer with an open case is refused
        db.add(client := User(role="client", email="x@example.com", password_hash="x"))
        db.flush()
        db.add(
            request := Request(
                client_id=client.id,
                lawyer_id=ids["approved"],
                status=RequestStatus.ACCEPTED.value,
            )
        )
        db.flush()
        db.add(Case(request_id=request.id, lawyer_id=ids["approved"]))
        db.commit()
    (live.backups / "deletions.json").write_text(json.dumps(listed))
    assert deletion_list_script.main(["reapply"]) == 1
    assert str(ids["approved_user"]) in capsys.readouterr().err
    (live.backups / "deletions.json").write_text("{broken")
    assert deletion_list_script.main(["save"]) == 1
    assert "ERROR" in capsys.readouterr().err
    settings = live.settings.model_copy(update={"backup_dir": None})
    monkeypatch.setattr(deletion_list_script, "get_settings", lambda: settings)
    assert deletion_list_script.main(["save"]) == 1
    assert "BACKUP_DIR" in capsys.readouterr().err


# --- the restore command -----


def test_the_restore_command_prints_counts_and_the_next_step(
    source, target, keys, monkeypatch, capsys
) -> None:
    backup = _backup(source)
    monkeypatch.setattr(restore_database, "get_settings", lambda: target.settings)
    args = [str(backup), "--identity", str(keys["right"][0])]
    args += ["--deletions", str(source.backups / "deletions.json")]
    assert restore_database.main(args) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["backup"] == backup.name
    assert "cron" in out.err
    assert CLIENT_EMAIL not in out.out + out.err
    assert restore_database.main(args) == 1  # not into the same place again
    assert "already holds images" in capsys.readouterr().err
