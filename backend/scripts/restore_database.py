"""Restore a backup into an EMPTY database and image folder (SCRUM-518).

Refuses a target that holds anything; there is no option to overwrite. Then
applies the deletions made after the backup (services.security.deletion_list).
Follow docs/backups.md: the app and every cron job stay off until someone has
checked the data. DATABASE_URL and VERIFICATION_STORAGE_DIR name the new, empty
target. From backend/:

    uv run python -m scripts.restore_database /backups/tawkeel-20270101T010000Z \\
        --identity /media/usb/backup.key --deletions /backups/deletions.json
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

# Run as a script, Python only sees backend/: add the repository root so that
# ``services`` imports (as load_corpus does).
BACKEND_DIR = Path(__file__).resolve().parents[1]
for _path in (BACKEND_DIR.parent, BACKEND_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from services.lawyers.verification_states import VerificationStatus  # noqa: E402
from services.security.deletion_list import (  # noqa: E402
    DeletionList,
    DeletionListError,
    load_deletion_list,
    reapply_deletions,
)
from services.security.verification_storage import (  # noqa: E402
    EncryptedVerificationStore,
)
from sqlalchemy import Connection, Engine, select, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.core.config import Settings, get_settings  # noqa: E402
from app.core.error_tracking import report_script_errors  # noqa: E402
from app.db.models import LawyerProfile  # noqa: E402
from app.db.session import create_app_engine  # noqa: E402
from scripts.backup_database import (  # noqa: E402
    CHUNK,
    DUMP,
    IMAGES,
    MANIFEST,
    NAME,
    SUMS,
    BackupError,
    check_tools,
    connection_args,
    private_files,
    server_major,
    sha256,
    table_counts,
)

# Anything a person or a migration could have made. Not counted: what an
# extension owns (a new database may already have pgvector).
LEFTOVERS = text("""
    SELECT count(*) FROM (
        SELECT 'pg_class'::regclass AS kind, oid, relnamespace AS space FROM pg_class
        UNION ALL
        SELECT 'pg_proc'::regclass, oid, pronamespace FROM pg_proc
        UNION ALL
        SELECT 'pg_type'::regclass, oid, typnamespace FROM pg_type
    ) AS object
    JOIN pg_namespace ON pg_namespace.oid = object.space
    WHERE nspname <> 'information_schema' AND nspname NOT LIKE 'pg\\_%'
      AND NOT EXISTS (
        SELECT FROM pg_depend
        WHERE classid = object.kind AND objid = object.oid AND deptype = 'e'
      )
""")


def _check_files(backup: Path) -> dict:
    """The manifest, once every file matches SHA256SUMS."""
    if not NAME.fullmatch(backup.name):
        raise BackupError(f"{backup} is not a finished backup (tawkeel-<time>)")
    try:
        lines = (backup / SUMS).read_text().splitlines()
        sums = {name: digest for digest, name in (line.split("  ") for line in lines)}
        for name in (DUMP, IMAGES, MANIFEST):
            if sha256(backup / name) != sums.get(name):
                raise BackupError(
                    f"{name} is damaged (its checksum does not match): copy it "
                    "again from the second machine, or use another backup"
                )
        return json.loads((backup / MANIFEST).read_text())
    except OSError as exc:
        raise BackupError(f"{exc.filename} is missing or unreadable") from exc
    except ValueError as exc:
        raise BackupError(f"{SUMS} is damaged: use another backup") from exc


def _check_target(conn: Connection, manifest: dict) -> None:
    if (major := server_major(conn)) != manifest["postgres"]:
        raise BackupError(
            f"The backup is from PostgreSQL {manifest['postgres']} but this "
            f"server is version {major}: use the same version"
        )
    if conn.scalar(LEFTOVERS):
        raise BackupError(
            f"The database {conn.engine.url.database!r} is not empty. Restore only "
            "into a new, empty database"
        )
    check_tools("pg_restore", major)


@contextmanager
def _decrypted(path: Path, identity: Path) -> Iterator[IO[bytes]]:
    with subprocess.Popen(
        ["age", "--decrypt", "--identity", str(identity), str(path)],
        stdout=subprocess.PIPE,
    ) as age:
        if not age.stdout.peek(1):
            raise BackupError(
                f"age could not open {path.name}: {identity} is not the private key "
                "this backup was made for"
            )
        yield age.stdout
        age.stdout.read()
    if age.returncode != 0:
        raise BackupError(f"age failed on {path.name} (exit code {age.returncode})")


def _restore_database(settings: Settings, path: Path, identity: Path) -> None:
    conninfo, env = connection_args(settings)
    # One transaction: it all goes in, or nothing does.
    command = ["pg_restore", "--single-transaction", "--no-owner", "--no-privileges"]
    with _decrypted(path, identity) as dump:
        pg_restore = subprocess.Popen(
            [*command, f"--dbname={conninfo}"], stdin=subprocess.PIPE, env=env
        )
        try:
            shutil.copyfileobj(dump, pg_restore.stdin, CHUNK)
            pg_restore.stdin.close()
        except BrokenPipeError:
            pass  # pg_restore stopped; its exit code is checked below
        except BaseException:
            pg_restore.kill()
            raise
        finally:
            code = pg_restore.wait()
        if code != 0:
            raise BackupError(f"pg_restore failed (exit code {code})")


def _check_counts(engine: Engine, manifest: dict) -> None:
    with engine.connect() as conn:
        found = table_counts(conn)
        alembic = conn.scalar(text("SELECT version_num FROM alembic_version"))
    expected = manifest["tables"]
    wrong = [t for t in expected | found if expected.get(t) != found.get(t)]
    if wrong or alembic != manifest["alembic"]:
        raise BackupError(
            "The restored data is NOT complete, do not use it. Rows differ in: "
            f"{', '.join(wrong) or 'alembic_version'}. Drop this database, empty "
            "VERIFICATION_STORAGE_DIR and use another backup"
        )


def _reapply(
    engine: Engine, store: EncryptedVerificationStore, deletions: DeletionList
) -> dict[str, int]:
    todo = (
        "The data is restored but some deletions were NOT applied again. Keep the "
        "app off (docs/backups.md, 'Deletions')."
    )
    try:
        with Session(engine) as db:
            counts, refused = reapply_deletions(db, store, deletions)
            waiting = db.scalars(
                select(LawyerProfile.id).where(
                    LawyerProfile.verification_status == VerificationStatus.PENDING
                )
            ).all()
    except Exception as exc:
        raise BackupError(f"{todo} {type(exc).__name__}") from exc
    if refused:
        raise BackupError(f"{todo} Users: {', '.join(map(str, refused))}")
    # Approved after the backup: pending again, but their images are gone.
    counts["pending_without_images"] = sum(
        not any(store.present(profile_id).values()) for profile_id in waiting
    )
    return counts


def restore(
    settings: Settings, backup: Path, *, identity: Path, deletions: Path
) -> dict:
    # Every check that can fail comes before the first write.
    manifest = _check_files(backup)
    try:
        listed = load_deletion_list(deletions)
    except DeletionListError as exc:
        raise BackupError(str(exc)) from exc
    images = Path(settings.verification_storage_dir)
    store = EncryptedVerificationStore(images)
    if store.entries():
        raise BackupError(f"VERIFICATION_STORAGE_DIR {images} already holds images")
    connection_args(settings)  # a bad URL fails here, without showing it
    engine = create_app_engine(settings.sqlalchemy_database_url)
    try:
        with engine.connect() as conn:
            _check_target(conn, manifest)
        try:
            with (
                private_files(),
                _decrypted(backup / IMAGES, identity) as stream,
                tarfile.open(fileobj=stream, mode="r|") as tar,
            ):
                images.mkdir(parents=True, exist_ok=True)
                tar.extractall(images, filter="data")
            _restore_database(settings, backup / DUMP, identity)
        except BaseException:  # the database rolled back: leave no images either
            for name in store.entries():
                shutil.rmtree(images / name)
            raise
        _check_counts(engine, manifest)
        counts = _reapply(engine, store, listed)
    finally:
        engine.dispose()
    return {
        "backup": backup.name,
        "alembic": manifest["alembic"],
        "images": manifest["images"],
        "rows": sum(manifest["tables"].values()),
        **counts,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("backup", type=Path, help="the tawkeel-<time> folder")
    parser.add_argument(
        "--identity", type=Path, required=True, help="the age private key file"
    )
    parser.add_argument(
        "--deletions", type=Path, required=True, help="the newest deletions.json"
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    try:
        with report_script_errors(settings):
            summary = restore(
                settings,
                args.backup,
                identity=args.identity,
                deletions=args.deletions,
            )
    except BackupError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    print(
        "Restored. Keep the app and every cron job off until the data is checked: "
        "docs/backups.md, 'After the restore'.",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
