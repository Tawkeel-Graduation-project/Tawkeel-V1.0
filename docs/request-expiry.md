# Cancelling and expiring requests (SCRUM-575)

A request a lawyer has not answered (`sent`) can end in two more ways: the client cancels it, or it expires. Both are final. The client can then send the same approved summary to another lawyer.

## Rules

- **Time limit:** a flat 48 hours from sending, `REQUEST_EXPIRE_AFTER_HOURS`. **Noura still has to confirm the number.**
- **Late answers:** a lawyer can still accept or decline after 48 hours, until the job has changed the status.
- **Suggestions:** a lawyer who let a request expire is left out of `GET /client/intakes/{id}/lawyers` for that intake. Sending to them directly still works. A lawyer whose request was cancelled is still suggested.
- **The summary:** after a cancel, an expiry or a decline (by the lawyer or the system) the lawyer's API returns `summary: null`. The client can still read it.
- **Records:** one audit event (`request.cancelled` by the client, `request.expired` by the system) and the notifications in `docs/notifications.md`, in the same transaction as the change. `responded_at` stays null: the lawyer did not answer.

## Cancel endpoint

`POST /client/requests/{request_id}/cancel`, no body.

| Status | When |
|---|---|
| 200 | Cancelled. The body is the same as `GET /client/requests/{request_id}`, with `status: "cancelled"` |
| 403 | Another client's request, or not a client |
| 404 | No such request |
| 409 | No longer `sent`: `{"detail": "This request is already accepted"}` (or `declined`, `expired`, `cancelled`). Reload it: the lawyer may have just answered |

## Send limits

`POST /client/intakes/{id}/send` refuses a client who sent too many requests in the last 24 hours. Otherwise sending and cancelling could be repeated to flood a lawyer with notifications.

| Limit | Setting | Default |
|---|---|---|
| To the same lawyer | `REQUEST_LIMIT_PER_LAWYER` | 3 |
| To all lawyers | `REQUEST_LIMIT_PER_CLIENT` | 10 |

- Every request counts, however it ended: cancelled, declined and expired too. A refused send does not count.
- The count comes from the `requests` table, so a restart does not reset it, and two sends at once cannot both take the last place.
- After a cancel, a decline or an expiry the client can still send to another lawyer, up to the second limit.

The answer is 429, with `Retry-After` in seconds:

```json
{"detail": {"code": "lawyer_request_limit", "message_ar": "…", "retryable": false, "retry_after_seconds": 81234}}
```

- `code`: `lawyer_request_limit` (another lawyer still works) or `client_request_limit` (no lawyer works for now).
- `retry_after_seconds`: the same as `Retry-After`, which a browser on another origin can't read. It is when this same send can go through, so with both limits reached it is the longer wait.
- `retryable: false`: don't retry automatically or show a retry button; show `message_ar`.

## When someone deletes their account at the same moment

Sending, cancelling, accepting, declining, unverifying a lawyer and deleting an account take their database locks in one order: lawyer profile, users, intake, requests. So they wait for each other, the deletion always completes, and the other call gets a 409 with the final state (`deleted` if the client's data is gone), or a 404 for a send. New code that changes a request must go through `transition_request`, which does this. The expiry job locks the request first, but gives up after half a second and tries again on its next run.

## The expiry job

**On any database that already holds old requests, run it with `--dry-run` first.** The first real run closes every overdue request at once and notifies both sides, and that cannot be undone.

```bash
cd backend
uv run python -m scripts.expire_requests --dry-run   # counts only, changes nothing
uv run python -m scripts.expire_requests
```

It runs with the app's own environment and prints one JSON line of counts, never names or ids:

```json
{"dry_run": false, "expired": 3, "failed": 0, "retry_later": 0}
```

- `expired`: closed now (with `--dry-run`: would be closed).
- `retry_later`: a row was busy, for example because the user is deleting their data. The request stays `sent` and the next run takes it.
- `failed`: any other error. The request stays `sent`, the log has the error type, and the command exits 1.

Each request has its own transaction, so one failure never stops the others. Running it again, or twice at once, is safe.

### Scheduling it

**After restoring a backup, keep this job off** until someone has run it with `--dry-run` and checked the number: it would close every request that got old during the outage, and notify both sides ([backups.md](backups.md#after-the-restore)).

There is no scheduler in the app: run the command from the host, every 15 minutes. `flock` skips a run while the previous one is still going.

```cron
*/15 * * * * cd /srv/tawkeel/backend && set -a && . ../.env && set +a && unset MIGRATION_DATABASE_URL && flock -n /tmp/tawkeel-expire-requests.lock /usr/local/bin/uv run python -m scripts.expire_requests >> /var/log/tawkeel/expire-requests.log 2>&1
```

Docker Compose, from the repository root (the image holds this script):

```cron
*/15 * * * * cd /srv/tawkeel && flock -n /tmp/tawkeel-expire-requests.lock docker compose run --rm --no-deps -T -e MIGRATION_DATABASE_URL= app python -m scripts.expire_requests >> /var/log/tawkeel/expire-requests.log 2>&1
```
