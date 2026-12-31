# Backups and restore (SCRUM-518)

**Something is broken right now?** Go to [Full restore](#full-restore-step-by-step) and follow the steps in order.

Every day one script makes an encrypted backup of the database and the lawyers' verification images. The server can make backups but **cannot read them**: it has only a public key. A second machine **in Egypt** pulls a copy. Nothing goes to a cloud provider or leaves Egypt.

## What a full recovery needs

| Needed | Where it is | In the backup? |
|---|---|---|
| The database, with the `vector` (pgvector) and `btree_gist` extensions | `db`, PostgreSQL 17 | Yes: `database.dump.age` |
| The verification images (already encrypted by the app) | `VERIFICATION_STORAGE_DIR` | Yes: `images.tar.age` |
| `deletions.json`: what was deleted, so it does not come back | `BACKUP_DIR` | Next to it, copied every 10 minutes |
| `VERIFICATION_ENCRYPTION_KEY`: without it no image can be opened | `.env` on the server | **No. Keep it in the password manager** |
| `REDACTION_ENCRYPTION_KEY`, `REDACTION_HMAC_KEY`: without them the hidden personal values in chats and cases can't be read or matched | `.env` | **No. Password manager** |
| The backup **private key** (`AGE-SECRET-KEY-...`) | Never on the server | **No. See [Keys](#keys-who-holds-what)** |
| The rest of `.env` (`JWT_SECRET_KEY`, database password, Resend, Sentry) | `.env` | No. These can be replaced: a new `JWT_SECRET_KEY` only signs everyone out |

A backup without the app's keys brings back rows and files nobody can read. Keys stored next to a backup make its encryption useless. So: backups in one place, keys in another.

Not in the backup: `.cache/rag_answers.json` (saved chat answers; the app builds it again) and `data/eval/results` (in git).

## What a backup is

```text
/srv/tawkeel-backups/
  deletions.json                 ids and times only, no names; grows, never shrinks
  tawkeel-20270101T003000Z/      the time is UTC
    database.dump.age            pg_dump, encrypted with age
    images.tar.age               the images, encrypted with age
    manifest.json                versions and row counts, no personal data
    SHA256SUMS                   checksums of the three files
```

- A folder named `tawkeel-<time>` is always complete. The script works in a `.partial-...` folder and renames it at the very end. If a run fails or is killed, no `tawkeel-` folder appears.
- `pg_dump` pipes straight into `age`: nothing unencrypted is written to disk. Files are readable by one user only.
- Backups older than `BACKUP_RETENTION_DAYS` (default 14) are deleted **only after** a new one succeeded. If backups fail for a month, the old ones all stay.
- [age](https://age-encryption.org) is a small, widely used encryption tool. It needs no key server or keyring, its key is one line of text, and it is a package in Debian and Ubuntu.
- You can lose up to one day of data (what was written since the last backup).

## First setup

**1. Make the key pair, on a team member's laptop, never on the server** (`sudo apt install age`):

```bash
age-keygen -o tawkeel-backup.key
```

It prints `Public key: age1...`. The file `tawkeel-backup.key` is the private key. Store it as [Keys](#keys-who-holds-what) says, then delete it from the laptop.

**2. On the server,** create the folder, best on another disk. The scripts run as user 10001, and never create this folder themselves, so an unmounted disk is an error and not a silent backup to the wrong place:

```bash
sudo install -d -m 0700 -o 10001 -g 10001 /srv/tawkeel-backups
```

**3. In the server's `.env`** set `BACKUP_PUBLIC_KEY=age1...` (the public key).

**4. Make the first backup by hand:**

```bash
docker compose run --rm --no-deps -v /srv/tawkeel-backups:/backups -e MIGRATION_DATABASE_URL= app python -m scripts.backup_database
```

It prints counts only, for example `{"backup": "tawkeel-20270101T003000Z", "bytes": 29294243, "deleted_old": 0, "images": 48, "rows": 2990}`.

`-e MIGRATION_DATABASE_URL=` keeps the table owner's URL out of jobs that don't migrate ([setup.md](setup.md)).

**5. Schedule it.** `sudo crontab -e` on the server (times are the server's):

```cron
30 2 * * * cd /srv/tawkeel && docker compose run --rm --no-deps -T -v /srv/tawkeel-backups:/backups -e MIGRATION_DATABASE_URL= app python -m scripts.backup_database >> /var/log/tawkeel/backup.log 2>&1
*/10 * * * * cd /srv/tawkeel && docker compose run --rm --no-deps -T -v /srv/tawkeel-backups:/backups -e MIGRATION_DATABASE_URL= app python -m scripts.deletion_list save >> /var/log/tawkeel/deletion-list.log 2>&1
```

**6. Restore this first backup** as in [Monthly restore check](#monthly-restore-check). Until then you don't know that you hold the right private key.

Without Docker, run the same commands from `backend/` with `uv run python -m ...` and `BACKUP_DIR` set. The machine needs `age` and the PostgreSQL **17** client; the script refuses another version. If the database image moves to PostgreSQL 18, change `postgresql-client-17` in `backend/Dockerfile` in the same pull request.

## The second machine, in Egypt

A backup on the same server is lost with the server. A second machine, in another building and in Egypt, **pulls** the backups. It pulls so that someone who breaks into the server can't reach the copies.

On the second machine, as root, with an SSH key that may only read that folder on the server (`command="rrsync -ro /srv/tawkeel-backups"` in the server's `authorized_keys`):

```cron
30 4 * * *   rsync -a --exclude='.*' tawkeel-server:/ /srv/tawkeel-backups/
*/10 * * * * rsync -a tawkeel-server:/deletions.json /srv/tawkeel-backups/deletions.json
0 6 * * *    cd /srv/tawkeel-backups && ls -d tawkeel-*Z | sort | head -n -14 | xargs -r rm -r --
```

- No `--delete`: if the server's backups vanish, the copies stay.
- The last line keeps the newest 14 backups by count, so it never deletes the only good one. Use the same number as `BACKUP_RETENTION_DAYS`.
- Encrypt that machine's disk, and never keep the private key or the app's keys on it.

## Are the backups healthy?

A failed backup exits with an error, writes `ERROR: ...` to `/var/log/tawkeel/backup.log`, and is reported to Sentry or GlitchTip if `SENTRY_DSN` is set. **A backup that never started reports nothing.** So once a week, look **on the second machine**:

```bash
cd /srv/tawkeel-backups && newest=$(ls -d tawkeel-*Z | sort | tail -1) && echo "$newest" && (cd "$newest" && sha256sum -c SHA256SUMS) && ls -l deletions.json
```

Healthy means: the newest is from today or yesterday, three times `OK`, `deletions.json` is minutes old, and the size is close to last week's.

| `ERROR` | What to do |
|---|---|
| `Another backup is already running` | Wait. If it stays, look for a stuck `pg_dump` |
| `BACKUP_DIR ... must be an existing folder` | The backup disk is not mounted, or `-v` is missing |
| `... has no images: is it the right folder?` | The image volume is not mounted. If every waiting lawyer really has no images (after a restore), decide on them first, see [After the restore](#after-the-restore) |
| `pg_dump is version ... but the server is ...` | Install the matching client (see above) |
| `pg_dump failed`, `age failed` | The lines above it say why. Often a full disk (`df -h`) or a database that is down |
| `The backup itself is good, but: The deletion list ...` | Copy `deletions.json` back from the second machine and run it again. Don't delete it: it is what keeps deleted people deleted |

## Full restore, step by step

Two people if you can: one types, one reads. **Don't delete anything of the old system.** The restore script refuses a database or an image folder that holds data, and no option changes that.

**1. Stop everything on the old server,** if it still runs. Turn off **every** cron job (`sudo crontab -e`, put `#` before each line), then:

```bash
docker compose stop
```

**2. Get the newest `deletions.json`** from the server or the second machine, whichever is **newer**, and the newest backup. A backup is good if `sha256sum -c SHA256SUMS`, run inside its folder, says `OK` three times. Put both in `/srv/tawkeel-backups` on the machine you restore on, owned by user 10001:

```bash
sudo chown -R 10001:10001 /srv/tawkeel-backups
```

**3. Check out the same version of the code** that made the backup. `manifest.json` names its migration in `alembic`: `backend/alembic/versions/` must have a file with that id, and it must be the newest one (`uv run alembic heads`).

**4. Prepare `.env`** with the **same** `VERIFICATION_ENCRYPTION_KEY`, `REDACTION_ENCRYPTION_KEY` and `REDACTION_HMAC_KEY` from the password manager, and a **new** `JWT_SECRET_KEY`. The new one signs everyone out: passwords changed after the backup are back to the old ones, so old sessions must not survive.

**5. Start a new, empty database.** The new project name (`-p tawkeel-restored`) gives new, empty volumes and leaves the old ones alone. Use it in every command from here on:

```bash
docker compose -p tawkeel-restored up -d --wait db
```

**6. Bring the private key, in memory only.** `/dev/shm` is not a disk. Paste the `AGE-SECRET-KEY-...` line, then press Enter and Ctrl+D:

```bash
sudo install -m 0400 -o 10001 /dev/stdin /dev/shm/backup.key
```

**7. Restore** (use your backup's name):

```bash
docker compose -p tawkeel-restored run --rm --no-deps -v /srv/tawkeel-backups:/backups:ro -v /dev/shm/backup.key:/backup.key:ro -e MIGRATION_DATABASE_URL= app python -m scripts.restore_database /backups/tawkeel-20270101T003000Z --identity /backup.key --deletions /backups/deletions.json
```

**8. Remove the key,** whatever step 7 said:

```bash
sudo rm /dev/shm/backup.key
```

**9.** Go on with [After the restore](#after-the-restore). The app and the cron jobs are still off.

| Step 7 says | What it means, what to do |
|---|---|
| `... is damaged` or `is missing` | That file is not what was backed up. Copy it again from the second machine, or use another backup |
| `... is not the private key this backup was made for` | Wrong or incomplete key file. Try the other holder's copy |
| `The backup is from PostgreSQL ...` | Start the database with that version |
| `The database ... is not empty`, `... already holds images` | You are not in the new project. Check `-p tawkeel-restored`. **Never empty a database to get past this** |
| `The deletion list ... is missing or unreadable` | Get it from the second machine. Lost everywhere: decide as a team, because people who deleted their data after the backup will be back. `{"users": {}, "images": {}}` is an empty list |
| `pg_restore failed` | Nothing was written. The lines above it say why |
| `The restored data is NOT complete` | Remove this new project (`docker compose -p tawkeel-restored down --volumes`, check the name twice) and use another backup |
| `... some deletions were NOT applied again` | See [Deletions](#deletions) |

Nothing is written until the checksums, the versions, the deletion list and the empty target are checked. A restore that fails before the data is in leaves the target empty, so you can fix the cause and run step 7 again.

## After the restore

The app and every cron job stay off until someone has checked the data. **`expire_requests` is the dangerous one:** every request that got old during the outage would be closed at once, and both sides notified.

1. **Read the counts** the restore printed. `rows` and `images` are what the backup had. `users_deleted`, `images_deleted`: deletions applied again. `users_not_in_backup`: they registered after the backup, nothing to do.
2. **Newer code than the backup?** Only now, move to it and run `uv run alembic upgrade head` from `backend/`. The container migrates when it starts (step 4), but step 3 already needs the new tables.
3. **Delete the old guest sessions again,** before the app starts. The deletion list does not name guests, so the guest chats that the cleanup deleted after the backup are back until this runs:

```bash
docker compose -p tawkeel-restored run --rm --no-deps -e MIGRATION_DATABASE_URL= app python -m scripts.cleanup_guests
```

4. **Start the app** and check it. `/health` must answer 200. That only proves the app runs, not that it reaches the database or that the data is there, so do step 5 too:

```bash
docker compose -p tawkeel-restored up -d --wait && curl -i http://localhost:8000/health
```

5. **Look at the data:** sign in as an admin, open a few lawyers, a case and an image in the review queue. If an image doesn't open, `VERIFICATION_ENCRYPTION_KEY` is wrong.
6. **`pending_without_images` above 0:** lawyers who were decided after the backup. They are `pending` again, but their images were deleted and stay deleted. In the review queue, approve them if you know they had been approved; otherwise reject with "unreadable document", so they can upload again.
7. **Requests that would expire.** This changes nothing and prints how many:

```bash
docker compose -p tawkeel-restored run --rm --no-deps -e MIGRATION_DATABASE_URL= app python -m scripts.expire_requests --dry-run
```

   Many? The lawyers had no chance to answer during the outage. Set `REQUEST_EXPIRE_AFTER_HOURS` higher for a few days (at most 720), and run the dry run again.
8. **Turn the cron jobs on again, one at a time, in this order:** the deletion list, a backup (run it once by hand), the guest cleanup, the image purge (`--dry-run` first), and **`expire_requests` last**. The lines need `-p tawkeel-restored` too.
9. **Tell people.** What was written after the backup is gone: sign-ups, requests, messages, and credits used or granted. Anyone who changed their password since must use the old one, then change it again.
10. **Create the read-only analytics user again,** if you use one ([analytics.md](analytics.md#the-read-only-user)): database users are not in a backup.
11. Keep the old volumes until everyone agrees the restore is good. Then delete them, because they hold personal data.

## Deletions

A backup can hold a person who used delete-my-data the next day, or images that were deleted when the lawyer was approved. They must not come back.

The database records both (`users.deleted_at`, and the audit events `lawyer.verified`, `lawyer.unverified` and `verification.documents_purged`), but a restore brings back an older copy of those records too. So `scripts.deletion_list save` copies them every 10 minutes to `deletions.json`, outside the database: user ids, lawyer profile ids and times, nothing else. Every backup run does it too. The restore then:

- runs the same delete-my-data code for each listed user, oldest first;
- deletes each listed lawyer's images that are older than their purge. Images uploaded again later stay.

A new kind of deletion that must survive a restore has to be added to `services/security/deletion_list.py`.

**Limits.** If the server is lost completely, deletions from the last 10 to 20 minutes may not have reached the second machine. Guest sessions are not listed: they end by themselves, and SCRUM-541's job deletes ended ones.

**If the restore says some deletions were NOT applied,** keep the app off:

- *It names a Python error:* the code is newer than the backup. Run `uv run alembic upgrade head`, then the command below.
- *It lists user ids:* the rules refuse them, because the lawyer has an open case in the restored data. They were deleted with no open case, so the case ended after the backup. No screen closes a case yet, so ask a backend developer to check it and close it. Then run the command below; it is safe to run again.

```bash
docker compose -p tawkeel-restored run --rm --no-deps -v /srv/tawkeel-backups:/backups -e MIGRATION_DATABASE_URL= app python -m scripts.deletion_list reapply
```

**How long deleted data stays in backups:** until the last backup that holds it is deleted, at most `BACKUP_RETENTION_DAYS` (14) days, encrypted, on both machines. The privacy notice must say so.

## Keys: who holds what

| Key | Who, where | Never |
|---|---|---|
| Backup **private** key | **Two** people from the team, each a copy offline: a USB stick or paper, in a locked place, in two buildings. *Names: to be decided* | On the server, on the second machine, in `.env`, git, Jira, a chat or an email |
| Backup public key | `.env` on the server | (not a secret) |
| `VERIFICATION_ENCRYPTION_KEY`, `REDACTION_ENCRYPTION_KEY`, `REDACTION_HMAC_KEY` | `.env` on the server, and the team's password manager | Next to a backup, or together with the private key |

- **Lose the private key and every backup is lost.** Nobody can recover it. That is why there are two copies, and a monthly check.
- **A key leaked, or a holder leaves:** make a new pair, put the new public key in `.env`, and run a backup. Keep the old private key until the last backup made with it is gone (14 days), then destroy it.
- The public key only encrypts. A checksum proves that a file is not damaged, not who made it, so limit who can write to the backup folders.

## Monthly restore check

A backup nobody restored is a hope. Once a month a key holder restores the newest one, on a machine **in Egypt** that is not the server. It holds real personal data for a few minutes, so use an encrypted disk and delete it at the end.

1. Copy the newest backup and `deletions.json` from the **second machine**, and prepare `.env` with the app's keys.
2. Follow steps 5 to 8 of the full restore, with `-p tawkeel-check` instead of `-p tawkeel-restored`.
3. Start only the app, **without any cron job, and with `APP_ENV=development` and `EMAIL_PROVIDER=console`** in `.env`, so nobody gets an email. `/health` must answer 200. Then sign in as an admin and open one image.
4. Delete it all. Check the project name twice:

```bash
docker compose -p tawkeel-check down --volumes
```

5. Add a line here:

| Date | Who | Backup | Restore took | Result |
|---|---|---|---|---|
| 2026-12-26 | SCRUM-518, test data | `tawkeel-20261226T042844Z` | 5.0 s | Good, see below |

## The restore drill of 26 December 2026

On new, throwaway containers with test data only: `pgvector/pgvector:pg17` and this repository's image (`pg_dump` 17.12, age 1.2.1).

**Data:** 2,990 rows in 23 tables: 25 clients with chats, requests, cases, meetings, consents and audit events, 2,000 legal articles with 1,024-number vectors, 50 encrypted redaction values, and 48 encrypted images of 400 KB for 12 lawyers.

**What was run,** in the image, with the variables of `docker-compose.yml`:

```text
python -m scripts.backup_database
  (then one client deleted their data and one lawyer was approved)
python -m scripts.deletion_list save
  (then the database container, its volume and the image folder were destroyed)
python -m scripts.restore_database /backups/tawkeel-20261226T042844Z --identity /key/backup.key --deletions ...
```

It was restored twice, into two new empty databases: once with the deletion list from the moment of the backup, to compare everything, and once with the newest list.

| Check | Result |
|---|---|
| Backup | 4.5 s, 28 MB |
| Restore | 5.0 s each |
| Tables, row counts, and a hash of every table's rows | 23 of 23 identical |
| Alembic head | identical, `b8e2c5f9a417` |
| Constraints 86, indexes 50, triggers 2, functions 2, extensions 2 | identical (without the casts PostgreSQL rewrites in `IN (...)` checks) |
| An update of `consents` | refused by the append-only trigger |
| Encrypted redaction values | 50 of 50 decrypted |
| Images | 48 of 48 decrypted, equal to the originals |
| Vector search | finds the right article first, distance 0 |
| With the newest list: the client who deleted their data | still deleted, no name or email |
| With the newest list: images of the lawyer approved later | gone (4 deleted) |
| A second restore over the restored one | refused |
| The app on the restored database | starts, a restored client can sign in |

These sizes are small. Note the time of the first real backup and restore here: that is how long an outage would last.

`backend/tests/test_backup_integration.py` repeats a smaller version of this in CI for every pull request, together with the failures: a dump that stops half way, a killed run, a damaged file, the wrong key, a target that is not empty, and two runs at once. To run it locally you need `age` and the PostgreSQL 17 client; without them it is skipped.

## Waiting for the server (SCRUM-598)

- Choose the server and the second machine, both in Egypt, and the backup disk.
- Decide the two key holders, make the key pair, and set `BACKUP_PUBLIC_KEY`.
- Create the folder, the cron lines and the read-only SSH key.
- Make the first real backup, restore it on another machine, and note the time.
- Set an alert for a backup that didn't run (`docs/monitoring.md`).
