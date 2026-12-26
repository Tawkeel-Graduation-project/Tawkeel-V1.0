"""Make one encrypted backup: the database and the verification images (SCRUM-518).

Writes BACKUP_DIR/tawkeel-<UTC time>/ with the database dump and the images,
both encrypted with age for BACKUP_PUBLIC_KEY, a manifest (counts and versions,
no personal data) and SHA256SUMS. This server can't read its own backups: the
private key is kept elsewhere. Nothing unencrypted is written to disk. After a
good backup, and only then, backups older than BACKUP_RETENTION_DAYS go.

Needs pg_dump of the server's major version, and age. Prints counts only. Exits
1 on any failure. Run it every day; see docs/backups.md. From backend/, with the
same environment as the app:

    uv run python -m scripts.backup_database
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO

# Run as a script, Python only sees backend/: add the repository root so that
# ``services`` imports (as load_corpus does).
BACKEND_DIR = Path(__file__).resolve().parents[1]
for _path in (BACKEND_DIR.parent, BACKEND_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import psycopg  # noqa: E402
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402
from services.lawyers.verification_states import VerificationStatus  # noqa: E402
from services.security.deletion_list import (  # noqa: E402
    DeletionListError,
    save_deletion_list,
)
from services.security.verification_storage import (  # noqa: E402
    EncryptedVerificationStore,
)
from sqlalchemy import Connection, func, select, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.core.config import Settings, get_settings  # noqa: E402
from app.core.error_tracking import report_script_errors  # noqa: E402
from app.db.models import LawyerProfile  # noqa: E402
from app.db.session import create_app_engine  # noqa: E402

DUMP, IMAGES, MANIFEST, SUMS = (
    "database.dump.age",
    "images.tar.age",
    "manifest.json",
    "SHA256SUMS",
)
DELETIONS = "deletions.json"
NAME_FORMAT = "tawkeel-%Y%m%dT%H%M%SZ"
NAME = re.compile(r"tawkeel-\d{8}T\d{6}Z")
PARTIAL = ".partial-"
CHUNK = 1024 * 1024


class BackupError(RuntimeError):
    """A backup or a restore can't go on. The message says why, for the person
    running it, and holds no secret and no personal data."""


def major_version(version: str) -> int:
    """17 from "pg_dump (PostgreSQL) 17.12 (Debian ...)"."""
    found = re.search(r"\) (\d+)", version)
    if found is None:
        raise BackupError(f"Unexpected version: {version!r}")
    return int(found[1])


def check_tools(tool: str, server_major: int) -> None:
    """``tool`` (pg_dump or pg_restore) matches the server, and age exists."""
    for name in (tool, "age"):
        if shutil.which(name) is None:
            raise BackupError(f"{name} is not installed (see docs/backups.md)")
    out = subprocess.run([tool, "--version"], capture_output=True, text=True)
    if (major := major_version(out.stdout)) != server_major:
        raise BackupError(
            f"{tool} is version {major} but the server is PostgreSQL "
            f"{server_major}: install the matching client"
        )


def connection_args(settings: Settings) -> tuple[str, dict[str, str]]:
    """The connection string without the password, for a command line, and the
    environment that carries the password."""
    try:
        params = conninfo_to_dict(settings.database_url)
    except psycopg.Error:  # its message repeats the URL, password included
        raise BackupError("DATABASE_URL is not a valid PostgreSQL URL") from None
    env = dict(os.environ)
    if password := params.pop("password", None):
        env["PGPASSWORD"] = str(password)
    return make_conninfo("", **params), env


def table_counts(conn: Connection) -> dict[str, int]:
    tables = conn.scalars(
        text(
            "SELECT quote_ident(tablename) FROM pg_tables "
            "WHERE schemaname = 'public' ORDER BY 1"
        )
    ).all()
    return {t: conn.scalar(text(f"SELECT count(*) FROM public.{t}")) for t in tables}


def server_major(conn: Connection) -> int:
    return int(conn.scalar(text("SHOW server_version_num"))) // 10000


def sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _fsync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def private_files() -> Iterator[None]:
    """Everything created inside is readable by this user only."""
    before = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(before)


@contextmanager
def _only_one(folder: Path) -> Iterator[None]:
    # The lock goes with the process, so a killed backup never blocks the next.
    with (folder / ".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError("Another backup is already running") from None
        yield


def _encrypt(path: Path, public_key: str, write: Callable[[IO[bytes]], None]) -> None:
    """Run ``write`` on a pipe into age; only its encrypted output reaches disk."""
    with path.open("xb") as out:
        age = subprocess.Popen(
            ["age", "--encrypt", "--recipient", public_key],
            stdin=subprocess.PIPE,
            stdout=out,
        )
        try:
            write(age.stdin)
            age.stdin.close()
        except BrokenPipeError:
            pass  # age stopped; its exit code is checked below
        except BaseException:
            age.kill()
            raise
        finally:
            code = age.wait()
        if code != 0:
            raise BackupError(f"age failed (exit code {code})")
    _fsync(path)


def _dump(settings: Settings, snapshot: str) -> Callable[[IO[bytes]], None]:
    conninfo, env = connection_args(settings)

    def write(stream: IO[bytes]) -> None:
        with subprocess.Popen(
            ["pg_dump", "--format=custom", f"--snapshot={snapshot}"]
            + [f"--dbname={conninfo}"],
            stdout=subprocess.PIPE,
            env=env,
        ) as dump:
            shutil.copyfileobj(dump.stdout, stream, CHUNK)
        if dump.returncode != 0:
            raise BackupError(f"pg_dump failed (exit code {dump.returncode})")

    return write


def _tar(files: list[Path], counts: list[str]) -> Callable[[IO[bytes]], None]:
    """The images as a tar stream. Each is at most 5 MiB and already encrypted
    by the app. Its time is kept: the restore compares it with later purges."""

    def write(stream: IO[bytes]) -> None:
        with tarfile.open(fileobj=stream, mode="w|") as tar:
            for path in files:
                try:
                    mtime = path.stat().st_mtime
                    data = path.read_bytes()
                except FileNotFoundError:  # purged since the list was made
                    continue
                info = tarfile.TarInfo(f"{path.parent.name}/{path.name}")
                info.size, info.mtime, info.mode = len(data), mtime, 0o600
                tar.addfile(info, io.BytesIO(data))
                counts.append(info.name)

    return write


def _write_backup(settings: Settings, folder: Path, now: datetime) -> dict:
    """Fill ``folder`` with a whole backup and return its manifest."""
    images_dir = Path(settings.verification_storage_dir)
    if not images_dir.is_dir():
        raise BackupError(f"VERIFICATION_STORAGE_DIR {images_dir} does not exist")
    connection_args(settings)  # a bad URL fails here, without showing it
    engine = create_app_engine(settings.sqlalchemy_database_url)
    try:
        with engine.connect().execution_options(
            isolation_level="REPEATABLE READ"
        ) as conn:
            # pg_dump reads the snapshot the counts are taken in, so the restore
            # can compare them.
            snapshot = conn.scalar(text("SELECT pg_export_snapshot()"))
            check_tools("pg_dump", major := server_major(conn))
            manifest = {
                "created_at": now.isoformat(),
                "postgres": major,
                "alembic": conn.scalar(text("SELECT version_num FROM alembic_version")),
                "tables": table_counts(conn),
            }
            pending = conn.scalar(
                select(func.count())
                .select_from(LawyerProfile)
                .where(LawyerProfile.verification_status == VerificationStatus.PENDING)
            )
            _encrypt(
                folder / DUMP, settings.backup_public_key, _dump(settings, snapshot)
            )
    finally:
        engine.dispose()

    # After the dump: every image the dump knows of is there, or was purged.
    files = EncryptedVerificationStore(images_dir).stored_files()
    if pending and not files:
        raise BackupError(
            f"{pending} lawyers wait for a review but VERIFICATION_STORAGE_DIR "
            f"{images_dir} has no images: is it the right folder?"
        )
    stored: list[str] = []
    _encrypt(folder / IMAGES, settings.backup_public_key, _tar(files, stored))
    manifest["images"] = len(stored)
    (folder / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
    _fsync(folder / MANIFEST)
    (folder / SUMS).write_text(
        "".join(f"{sha256(folder / n)}  {n}\n" for n in (DUMP, IMAGES, MANIFEST))
    )
    _fsync(folder / SUMS)
    _fsync(folder)
    return manifest


def _delete_old(folder: Path, cutoff: datetime) -> int:
    """Delete backups made before ``cutoff``, by the time in their name, and
    nothing this script didn't name. Called only after a good backup, which is
    newer than any cutoff (the retention is at least a day)."""
    deleted = 0
    for path in folder.iterdir():
        if not NAME.fullmatch(path.name) or not path.is_dir():
            continue
        if datetime.strptime(path.name, NAME_FORMAT).replace(tzinfo=UTC) < cutoff:
            shutil.rmtree(path)
            deleted += 1
    return deleted


def run_backup(settings: Settings, now: datetime | None = None) -> dict:
    now = (now or datetime.now(UTC)).replace(microsecond=0)
    folder = settings.backup_dir
    if folder is None or not folder.is_dir():
        # Never created here: a missing folder can mean the disk isn't mounted.
        raise BackupError(f"BACKUP_DIR ({folder}) must be an existing folder")
    if not re.fullmatch(r"age1[0-9a-z]+", settings.backup_public_key or ""):
        raise BackupError("BACKUP_PUBLIC_KEY must be an age public key (age1...)")
    with private_files(), _only_one(folder):
        for left in folder.glob(f"{PARTIAL}*"):  # from a backup that was killed
            shutil.rmtree(left)
        final = folder / now.strftime(NAME_FORMAT)
        partial = folder / f"{PARTIAL}{final.name}"
        partial.mkdir()
        try:
            manifest = _write_backup(settings, partial, now)
            partial.rename(final)
        except BaseException:
            shutil.rmtree(partial, ignore_errors=True)
            raise
        _fsync(folder)
        engine = create_app_engine(settings.sqlalchemy_database_url)
        try:
            with Session(engine) as db:
                save_deletion_list(db, folder / DELETIONS)
        except DeletionListError as exc:
            raise BackupError(f"The backup itself is good, but: {exc}") from exc
        finally:
            engine.dispose()
        cutoff = now - timedelta(days=settings.backup_retention_days)
        deleted = _delete_old(folder, cutoff)
    return {
        "backup": final.name,
        "bytes": sum(f.stat().st_size for f in final.iterdir()),
        "deleted_old": deleted,
        "images": manifest["images"],
        "rows": sum(manifest["tables"].values()),
    }


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args(argv)
    settings = get_settings()
    try:
        with report_script_errors(settings):
            summary = run_backup(settings)
    except BackupError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
