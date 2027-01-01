# Lawyer verification, the review queue, image deletion and the verified badge (SCRUM-548, SCRUM-556, SCRUM-550)

Story SCRUM-494. Screens: SCRUM-546 (lawyer upload) and SCRUM-549 (admin review). Security review: SCRUM-683. Deleting images after the decision: SCRUM-556.

## Flow

```
not_submitted / rejected --upload 4 images, submit--> pending --approve--> approved (verified)
                                                       pending --reject---> rejected (reason shown)
```

`verified` is still the one flag matching and the client lists read; the database keeps it true exactly when the status is `approved`. Images are stored encrypted (AES-256-GCM) outside the web root. Only admins can open them, and every view is written to the audit log. The lawyer can upload and replace images only while `not_submitted` or `rejected`, and can never download them.

## When the images are deleted (SCRUM-556)

Images exist only while a review needs them. Until then they are encrypted and only admins can open them.

| When | What happens |
|---|---|
| Approved (queue approve or `/verify`) | All four images and their `documents` rows are deleted **after** the decision is committed. If the commit fails, nothing is deleted and the lawyer is still `pending`. |
| Rejected | Kept for `VERIFICATION_REJECTED_RETENTION_DAYS` (default 14) after `decided_at`, so the lawyer can replace only the bad image. `GET /lawyer/verification` shows the deadline in `documents_expire_at`. Submitting again stops the clock. After the deadline the purge job deletes them: `documents` turns all `false` and the lawyer must upload all four again. |
| `/unverify` | No images should be left (they went at approval). Anything that is left is deleted after the commit. An unverify that changes nothing (the lawyer was not verified) deletes nothing, so a pending lawyer's uploads are safe. |
| The lawyer deletes their data | Deleted after the commit (`/me/delete-data`, unchanged). |
| `pending`, or `not_submitted` with uploads in progress | Never deleted. |

If a delete after a commit fails (disk error), the error is logged without ids and the purge job deletes the files on its next run.

## Lawyer (role lawyer, consent required, own profile only)

| Call | Response |
|---|---|
| `GET /lawyer/verification` | `VerificationState` |
| `PUT /lawyer/verification/documents/{kind}` | `VerificationState`. The body is the file itself with its `Content-Type` (`image/jpeg`, `image/png` or `application/pdf`), at most 5 MiB. Not multipart. Replaces an earlier file of that kind. |
| `POST /lawyer/verification/submit` | `VerificationState`, now `pending` |

`kind`: `bar_card`, `id_front`, `id_back`, `selfie`.

```json
{
  "status": "rejected",
  "submitted_at": "2026-12-18T09:00:00.000000Z",
  "decided_at": "2026-12-18T11:30:00.000000Z",
  "rejection_reason_code": "unreadable_document",
  "rejection_note": "صورة البطاقة غير واضحة",
  "documents": {"bar_card": true, "id_front": true, "id_back": true, "selfie": true},
  "documents_expire_at": "2027-01-01T11:30:00.000000Z"
}
```

`documents_expire_at` is set only while `rejected` (`decided_at` + the retention days), otherwise `null`. Show it to the lawyer, for example "replace the image before {date}, or you will have to upload all four again". Once it has passed, `documents` is all `false`.

### Uploads are the raw request body, not multipart

Send the file itself as the body of the `PUT`, with the file's own `Content-Type`. Don't wrap it in `FormData`: a `multipart/form-data` request is refused with 415. There is no form field name. The server reads at most 5 MiB and stops reading a bigger body.

```ts
async function uploadVerificationDocument(
  kind: "bar_card" | "id_front" | "id_back" | "selfie",
  file: File, // from <input type="file" accept="image/jpeg,image/png,application/pdf">
  token: string,
) {
  const res = await fetch(`${API}/lawyer/verification/documents/${kind}`, {
    method: "PUT",
    headers: { Authorization: `Bearer ${token}`, "Content-Type": file.type },
    body: file, // the File itself: no FormData
  });
  if (!res.ok) throw await res.json(); // {detail: {code, message_ar?}}
  return res.json(); // VerificationState
}
```

Errors (`detail`):
- 409 `{"code": "verification_locked", "status": "pending"}`: upload or submit while `pending` or `approved`.
- 409 `{"code": "incomplete", "missing": ["id_back", "bar_card_number"]}`: submit before all four images and `full_name`, `niches`, `city`, `bar_card_number` are set. `bar_card_number` is set with `PATCH /lawyer/profile`. `full_name` and `bar_card_number` can't change while `pending` or `approved` (409 from `PATCH /lawyer/profile`, the detail names the field): the admin checked the ID against them. They can change again once rejected or unverified.
- 413 `too_large`, 415 `unsupported_type`, 422 `invalid_document` (empty, not really JPEG/PNG/PDF, or flagged by the malware scan), each with `message_ar`.
- 429 `rate_limited`: more than 20 uploads in 10 minutes.

## Admin (role admin)

| Call | Response |
|---|---|
| `GET /admin/verification/queue?limit=50&offset=0` | `[QueueItem]`, pending only, oldest submission first. `limit` 1–100. |
| `GET /admin/lawyers/{profile_id}/verification-docs/{kind}` | the decrypted image, with its real `Content-Type`, `Cache-Control: no-store` and `Content-Disposition: attachment`. 404 if the profile or the image doesn't exist. Every view is audited. |
| `POST /admin/lawyers/{profile_id}/verification/approve` | `AdminLawyer` |
| `POST /admin/lawyers/{profile_id}/verification/reject` with `{"reason_code": "…", "note": "…"}` | `AdminLawyer` |

```json
{
  "profile_id": "…",
  "full_name": "أ. منى",
  "email": "mona@example.com",
  "bar_card_number": "BAR-77",
  "city": "طنطا",
  "niches": ["labor"],
  "submitted_at": "2026-12-18T09:00:00.000000Z",
  "documents": {"bar_card": true, "id_front": true, "id_back": true, "selfie": true}
}
```

`AdminLawyer` (also what `GET /admin/lawyers`, `/verify` and `/unverify` return) is the lawyer's profile plus `email`, `created_at`, `verification_status`, `submitted_at`, `decided_at` and `rejection_reason_code`.

Reject reasons: `unreadable_document`, `mismatch_name`, `invalid_bar_card`, `selfie_mismatch`, `other`. `note` is optional, at most 500 characters, and required for `other`. The lawyer sees both.

Errors: 404 unknown profile; 409 `{"code": "not_pending", "status": "approved"}` when the lawyer isn't pending; 403 `{"code": "self_review"}` when the admin owns the profile (this applies to `/verify` and `/unverify` too).

`/verify` and `/unverify` stay for the demo: `/verify` sets `approved` from any status (no documents needed); `/unverify` sets `not_submitted`, so the lawyer uploads and submits again (their images were deleted when they were approved, and an unverify carries no reason to show them).

Unverifying also **declines every request still `sent` to the lawyer**, in the same transaction (see below).

## Who reaches clients, and the verified badge (SCRUM-550)

Only verified lawyers, whose account isn't deleted, appear in suggestions or can receive a request. Each path checks this itself:

| Path | Rule |
|---|---|
| `GET /client/lawyers` | verified and not deleted (`list_verified_lawyers`) |
| `GET /client/intakes/{id}/lawyers` (matching and its "why suggested" line) | the same list, minus lawyers who declined this intake |
| `POST /client/intakes/{id}/send` | re-checks the lawyer itself (verified, not deleted): 404 otherwise, even if the client kept an old id |
| Re-send after a decline | the same send check; a lawyer who declined this intake can't get it again (a system decline doesn't count) |
| `POST /lawyer/requests/{id}/accept` | 409 `{"code": "lawyer_not_verified", "message"}` unless the lawyer is verified now. Reading requests and cases, and declining, still work |

**Unverify** (`/admin/lawyers/{id}/unverify`): every request still `sent` to the lawyer is declined in the same transaction. Its audit event is `request.declined` with `{"status": "declined", "reason_given": false, "system": true}`, by the admin. The client then sees the request as `declined` with `declined_by_system: true` (and `decline_reason: null`), and can send the intake to another lawyer, or to the same one once they are verified again: a system decline doesn't count as the lawyer's decline (a real decline still blocks re-sending to that lawyer, and the matching list still leaves them out). Deleting the lawyer's data declines their sent requests the same way. Accepted requests and open cases are untouched. A notification to the client comes with SCRUM-571.

**The badge** (for SCRUM-551). Every lawyer object a client or a lawyer sees carries it, and it is the lawyer's status **now**, not when the request was sent. A deleted lawyer has no name and `false`.

| Response | Field |
|---|---|
| `GET /client/lawyers` items | `verified` (always `true` there) |
| `GET /client/intakes/{id}/lawyers` → `lawyers[]` | `verified` (always `true`) |
| `GET /client/requests`, `GET /client/requests/{id}` | `lawyer_verified`, next to `lawyer_name` |
| `GET/POST /client/intakes…` → `request`, `previous_requests[]` | `lawyer_name`, `lawyer_verified` (new) |
| `GET /client/cases`, `GET /client/cases/{id}` | `lawyer_id`, `lawyer_name`, `lawyer_verified` (new) |
| `GET/PATCH /lawyer/profile` (the lawyer's own) and the admin lawyer views | `verified` (unchanged) |

Show the badge when it is `true`. `declined_by_system: true` (on client requests and the intake's requests) means the platform declined it because the lawyer is no longer available: show "the lawyer is no longer available", not "declined", and offer another lawyer. The frontend does this (`requestStatusLabel`, `requestStatusMessage`), and leaves these requests out of `declinedLawyerIds`. The lawyer's own requests (`/lawyer/requests…`) carry the same flag and nothing about who or why: their screens show the request as closed by the platform (`LAWYER_STATUS_HINT.closed`), not as their own answer.

## Audit log

`verification.submitted` (the lawyer), `verification.approved`, `verification.rejected` (with `reason_code`, never the note), `verification.doc_viewed` (with `kind`, never the image), `verification.documents_purged` (by the purge job, actor = the system user `00000000-0000-0000-0000-000000000000`; `reason` and counts only: `{"lawyer_profile_id", "reason", "files", "document_rows"}`), plus `lawyer.verified` / `lawyer.unverified` from `set_verified`. Each holds `lawyer_profile_id`.

## Data deletion

Deleting a lawyer's data clears the bar card number, the review dates, the reason and the note, resets the status to `not_submitted`, and removes the image files. Whatever the lawyer saves about themselves (profile, account, documents, schedule) locks their profile, then their user row, as the deletion does: saved first, it is deleted too; sent after, it gets the 401 of a deleted user.

## The purge job

```bash
cd backend
uv run python -m scripts.purge_verification_documents --dry-run   # counts only, deletes nothing
uv run python -m scripts.purge_verification_documents
```

It runs with the app's own environment (`DATABASE_URL`, `VERIFICATION_STORAGE_DIR`, `VERIFICATION_ENCRYPTION_KEY`, `VERIFICATION_REJECTED_RETENTION_DAYS`). For each lawyer it deletes every image file and verification `documents` row when the reason is:

- `approved`: anything left after an approval;
- `rejected_expired`: rejected more than the retention days ago without submitting again;
- `deleted`: the user deleted their data;
- `orphan`: a store folder with no lawyer profile, a half-written file (`*.tmp`), or a `documents` row whose file is gone.

It deletes only what the store writes: UUID-named profile folders and, inside them, `<kind>.enc` and `<kind>.tmp`. Anything else in `VERIFICATION_STORAGE_DIR` (other files or folders, in the root or in a profile folder) is never deleted: the job counts it as `unknown_skipped` and logs a warning, so a wrong `VERIFICATION_STORAGE_DIR` can't wipe a shared folder.

For a `pending` or `not_submitted` lawyer it removes only orphans (half-written files and rows without a file), never their uploads. Each profile is locked (`FOR UPDATE`) while it is checked, so an upload or a decision can't happen halfway through. It is idempotent: a second run finds nothing. It writes one `verification.documents_purged` audit event per purged profile, and prints one JSON line of counts (never names or ids), for example:

```json
{"document_rows": 0, "dry_run": false, "files": 4, "profiles_rejected_expired": 1}
```

### Scheduling it

There is no scheduler in the app and none is needed: run the command from the host. Every hour is fine (a run with nothing to do is one query and a folder listing); at least once a day keeps rejected images within a day of their deadline. Run it on the machine (or in the container) that holds `VERIFICATION_STORAGE_DIR`.

cron (`crontab -e`, as the user that runs the backend):

```cron
17 * * * * cd /srv/tawkeel/backend && set -a && . ../.env && set +a && unset MIGRATION_DATABASE_URL && /usr/local/bin/uv run python -m scripts.purge_verification_documents >> /var/log/tawkeel/verification-purge.log 2>&1
```

systemd (`tawkeel-verification-purge.service` + `.timer`):

```ini
[Service]
Type=oneshot
WorkingDirectory=/srv/tawkeel/backend
EnvironmentFile=/srv/tawkeel/.env
# The table owner's URL is only for migrations.
UnsetEnvironment=MIGRATION_DATABASE_URL
ExecStart=/usr/local/bin/uv run python -m scripts.purge_verification_documents

[Timer]
OnCalendar=hourly
Persistent=true

[Install]
WantedBy=timers.target
```

Docker Compose: the image holds this script, but no `uv` (its virtualenv is on `PATH`), and the service is called `app`. The job doesn't migrate, so `-e MIGRATION_DATABASE_URL=` keeps the table owner's URL out of it. From the repository root, try it once with `--dry-run`:

```bash
docker compose run --rm --no-deps -e MIGRATION_DATABASE_URL= app python -m scripts.purge_verification_documents --dry-run
```

Then schedule it from the host's cron. It mounts the same `verification_docs` volume as the running backend:

```cron
17 * * * * cd /srv/tawkeel && docker compose run --rm --no-deps -T -e MIGRATION_DATABASE_URL= app python -m scripts.purge_verification_documents >> /var/log/tawkeel/verification-purge.log 2>&1
```

The images live in that volume, so `docker compose down --volumes` deletes them with the database.

## Backups

The daily backup (SCRUM-518, [backups.md](backups.md)) **includes** the images, so that waiting lawyers don't have to upload again after a disaster. They are encrypted twice there: by the app, and with a public key whose private key is not on the server.

So "the images are gone after the decision" holds for the server at once, and for the backups at most `BACKUP_RETENTION_DAYS` (default 14) days later, when the last backup that holds them is deleted. A rejected lawyer's images can exist, encrypted, for up to 14 + 14 days. The privacy notice must give these times.

A restore does not bring purged images back: each purge is copied to a list outside the database, and the restore deletes those images again. A lawyer who was approved after the backup is `pending` again without images; [backups.md](backups.md#after-the-restore) says what to do. The database's `documents` rows hold no image data.
