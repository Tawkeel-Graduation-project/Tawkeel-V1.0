# Error tracking and uptime checks (SCRUM-601)

The backend can report unexpected errors to [Sentry](https://sentry.io) or to a self-hosted [GlitchTip](https://glitchtip.com). Both tools take the same settings, and both can watch the API's uptime. **With no `SENTRY_DSN`, tracking is off and nothing is sent.**

## Turn it on

1. Create a project for the backend in Sentry (platform: Python) or in GlitchTip. With Sentry the reports are stored by another company, probably outside Egypt; a GlitchTip on our own server keeps them with us.
2. Copy the project's DSN into the server's `.env`. Never commit it or paste it in a chat.

   ```sh
   SENTRY_DSN=...
   SENTRY_ENVIRONMENT=production   # default: APP_ENV
   SENTRY_RELEASE=...              # e.g. the output of: git rev-parse --short HEAD
   ```

3. Restart the backend. A DSN that is not a valid URL stops the start. The cron scripts read the same settings.
4. If your plan allows it, set a rate limit on the DSN key. While the database is down, almost every request is an error.

## What is sent

Only these fields, chosen by an allowlist in `backend/app/core/error_tracking.py`:

- the type of the exception and of each exception that caused it;
- stack frames: file, function, module, line number;
- the route template (`/client/requests/{request_id}`), the method and the status code;
- environment, release, time and a random event id.

**Never sent:** exception messages, the real URL, query strings, request and response bodies, headers, cookies, user ids, IP addresses, local variables, source lines, database queries and parameters, prompts and answers, log lines, breadcrumbs, the server's name. The tracker does see the IP address of our server, as any site we connect to does.

Exception messages are left out completely, not redacted: they can quote what a client wrote, and redaction finds names and numbers but not the facts of a case. The full message is in the server's own log. If the filter itself fails, the event is dropped and the log says so.

`tests/test_error_tracking.py` puts personal data everywhere and checks that none of it is in the bytes that would be sent. Run it after every `sentry-sdk` upgrade: a new version can collect more.

## What is reported

| Reported | Not reported |
|---|---|
| An API error that no handler dealt with (500) | 4xx, validation, credits and AI budget limits, any `HTTPException` |
| A bug that breaks a streamed response, including the chat | AI provider errors in the chat stream (timeout, rate limit, outage) |
| A crash of `scripts.expire_requests` or `scripts.purge_verification_documents` | Errors the app handles itself: the local-model fallback, a chat answer that ends in the "try again" message, an email that failed, a refund that failed. They are in the log |
| Requests that could not be expired: one report per run | Requests that were busy (`retry_later`) |

A new cron script needs one line around its work: `with report_script_errors(settings):`. In our own code, `report_error(exc)` reports an error that is caught but unexpected.

A cron job that never starts reports nothing, and for the daily backup that matters most ([backups.md](backups.md#are-the-backups-healthy)). Look at its log, or have it call a GlitchTip "Heartbeat" monitor.

## Health endpoints

| Endpoint | Checks | Used by |
|---|---|---|
| `GET /health` | The process answers | The Docker healthcheck |
| `GET /health/ready`, from SCRUM-444 (PR #586) | The last background check of the database, the migrations, the law articles, the embeddings and the model: 200 or 503 | The uptime monitor |

**`/health/ready` is not in this change.** It comes with #586, and the uptime monitor waits for that merge. Until then only `/health` exists, and it says nothing about the database. Don't use `/health/ready` as the Docker healthcheck: restarting the app does not repair the database or the model.

## Uptime monitor and email alerts

**This part has to wait for `/health/ready` (#586) and for the public address of the API (SCRUM-598).**

1. **Uptime.** Create a monitor for `https://<api address>/health/ready`, expected status 200, every 1 to 5 minutes. In GlitchTip: *Create a New Uptime Monitor*, type GET (HEAD only once #586 answers it), and choose an *Associated project*, or no email is sent. Run it on a different server from the app: a monitor on the same machine goes down with it.
2. **Emails about errors.** In GlitchTip: the project's settings, *Project Alerts*, *Create New Alert*; it emails the project's team members. In Sentry: create an alert for new issues, and one for the uptime monitor.
3. **Test both.** Stop the database for a few minutes on a staging server: `/health/ready` must turn 503 within about 3 minutes, and the email must arrive.

What can be done now, and what cannot until the endpoint and the address exist:

| Now | After #586 and SCRUM-598 |
|---|---|
| Create the project, add the team, set the error alert | Create the uptime monitor and its alert |
| Try it from a laptop with a DSN of a test project | Set the production DSN, environment and release on the server |
| | The end-to-end test above |

## When an alert arrives

1. **Uptime:** open `/health` and `/health/ready`. Both fail: the server or the app is down (`docker compose ps`, `docker compose logs app`). Only `/health/ready` fails: `GET /v1/admin/health/ready` names the part when an admin can still sign in; otherwise look at the database first (`docker compose logs db`).
2. **Error:** open the report and note its time, route and exception type. Find that time in the app log (`docker compose logs --since ... app`): the full message and traceback are only there. Those lines can hold personal data, so don't paste them into Jira, GitHub or a chat.
3. **A failed cron script:** see its log under `/var/log/tawkeel/`, fix the cause and run it again. The scripts are safe to repeat (`docs/request-expiry.md`, `docs/verification.md`, `docs/backups.md`). After a restore, keep them off until the data is checked.
4. Open a Jira bug with the link to the report. Mark the report resolved when the fix is deployed.
5. If you ever see personal data in a report, delete the report, clear `SENTRY_DSN` to turn tracking off, and tell the team.

## For the frontend (SCRUM-602)

Use the same tool, with a **separate project** (its DSN is visible in the browser), and the same rules:

- Errors only: no tracing, session replay, profiling, logs or feedback widget.
- `@sentry/nextjs` 11 collects everything unless told not to; `sendDefaultPii` no longer exists. Turn off every `dataCollection` category: `userInfo`, `cookies`, `httpHeaders`, `httpBodies`, `urlQueryParams`, `genAI`, `databaseQueryData`, `graphQL`, `stackFrameVariables`, and set `frameContextLines` to 0. Check the options page of the version you lock.
- Breadcrumbs off: clicks, console lines and fetch URLs can hold case text and ids.
- Build a new event from an allowlist in `beforeSend`, and return `null` if that fails. No exception messages, and no `window.location`: it holds request ids and, on `/reset-password` and `/verify-email`, tokens. Send the route pattern (`/client/requests/[id]`).
- No DSN means the SDK is never started, so practice mode and CI send nothing.
- Don't report the API's 4xx answers. A 500 from the API is already reported here.
- Test it as `tests/test_error_tracking.py` does: personal data everywhere, a fake transport, and nothing found in what would be sent.
