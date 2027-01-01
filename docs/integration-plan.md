# January Vertical Slice — Integration Plan (SCRUM-440)

Part of SCRUM-288 *Integrate the end-to-end January vertical slice*.

**Goal:** login → question → cited answer → request a lawyer → intake → summary
→ approval → lawyer inbox → accept → case → audit trail, all running on the
deployed environment, with **no manual database edits**.

This plan maps every step to its screen, frontend call, backend endpoint and
tests, lists what deployment must configure, and records the gaps found while
integrating. SCRUM-441 (deploy) and SCRUM-442 (walkthrough and bug-bash) follow it.

---

## 1. The flow, step by step

Frontend calls live in `frontend/src/lib/`; backend routes in `backend/app/`.
"Behaviour tests" are the backend tests that already check the rules for that
step (status codes, ownership, audit). Every call in this table is also checked
by the contract tests (section 4).

| # | Step | Screen | Frontend call | Backend endpoint | Behaviour tests |
|---|------|--------|---------------|------------------|-----------------|
| 1 | Register / log in | `/register`, `/login` | `auth/api.ts` | `POST /auth/register`, `POST /auth/login`, `GET /auth/me` | `test_auth_integration`, `test_auth_security`, `test_rate_limit` |
| 2 | Ask a legal question | `/client/assistant` | `chat/api.ts` | `POST /client/chat/stream` (or `POST /client/chat`) | `test_rag_chain`, `test_rag_out_of_corpus`, `test_injection_smoke` |
| 3 | Cited answer (or a clear refusal) | `/client/assistant` | `chat/api.ts` (reply: `claims`, `citations`, `notice`) | same response | `test_rag_citations`, `test_rag_presenter`, `test_rag_out_of_corpus` |
| 4 | Request a lawyer | assistant → `/client/requests/{id}` | `intake/api.ts` `startIntake` | `POST /client/intakes` (201, or 200 if one is active) | `test_intake_start` |
| 5 | Intake questions | `/client/requests/{id}` | `intake/api.ts` `takeIntakeTurn` | `POST /client/intakes/{id}/turns` | `test_intake_turns`, `test_intake_agent` |
| 6 | Review and edit the summary | `/client/requests/{id}` | `intake/api.ts` `updateIntakeSummary` | `PATCH /client/intakes/{id}/summary` | `test_intake_summary`, `test_intake_summary_integration` |
| 7 | Approve the summary | `/client/requests/{id}` | `intake/api.ts` `approveIntakeSummary` | `POST /client/intakes/{id}/approve` | `test_intake_summary_integration`, `test_bypass` |
| 8 | Choose a lawyer and send | `/client/requests/{id}` | `intake/api.ts` `listLawyers`, `sendIntakeToLawyer` | `GET /client/lawyers`, `POST /client/intakes/{id}/send` (201; 429 with `code` and `retry_after_seconds` over the send limits, see `docs/request-expiry.md`) | `test_request_send`, `test_request_send_integration` |
| 9 | Lawyer inbox | `/lawyer/requests`, `/lawyer/requests/{id}` | `lawyer/api.ts` | `GET /lawyer/requests?status=`, `GET /lawyer/requests/{id}` | `test_lawyer_inbox`, `test_lawyer_inbox_integration` |
| 10 | Accept (or decline) | `/lawyer/requests/{id}` | `lawyer/api.ts` `answer` | `POST /lawyer/requests/{id}/accept`, `…/decline` | `test_request_respond`, `test_request_respond_integration`, `test_request_states` |
| 11 | Client sees the status | `/client/requests`, `/client/requests/{id}` | `intake/api.ts` `listClientRequests`, `getIntake` | `GET /client/requests`, `GET /client/intakes/{id}` | `test_request_status_integration` |
| — | Cancel an unanswered request, or it expires (SCRUM-575) | screen: SCRUM-576 | — | `POST /client/requests/{id}/cancel`, `scripts.expire_requests` (`docs/request-expiry.md`) | `test_request_cancel_expiry_integration` |
| 12 | Case opened | `/lawyer/cases`, `/lawyer/cases/{id}` | `lawyer/cases.ts` | `GET /lawyer/cases`, `GET /lawyer/cases/{id}`, `PATCH /lawyer/cases/{id}/notes` | `test_case_creation`, `test_case_creation_integration` |
| 13 | Audit trail | `/client/requests/{id}`, `/lawyer/requests/{id}`, `/lawyer/cases/{id}` | `audit/timeline.ts` | `GET /audit/timeline?request_id=` or `?case_id=` | `test_audit_timeline`, `test_audit_timeline_integration`, `test_audit_service` |
| — | Ownership on every step | — | `403` and `404` shown the same | all `/client/*`, `/lawyer/*`, `/audit/*` | `test_ownership`, `test_security_authorization`, `test_rbac_middleware` |

### Lawyer matching (SCRUM-352)

`GET /client/intakes/{id}/lawyers` returns the verified lawyers for one
approved intake, filtered and ranked by fixed rules in `services/matching/`
(no LLM, no paid placement):

1. **Niche**: only lawyers who list the intake's niche. No niche, or
   `unsure`: nobody is filtered out (note `niche_unknown`). Nobody in the
   niche: an empty list (note `no_niche_match`).
2. **Budget**: the budget is read from the intake's free text by code
   (Arabic or Western digits, "ألف/آلاف" as ×1000, a range counts as its top
   end; when some numbers carry a currency or "ألف", only those count, so a
   year in the same text is not the budget). A lawyer fits when their lowest
   fee is within it. No amount written:
   no filter (note `budget_unknown`). Nobody fits: the 3 lawyers whose lowest
   fee is closest, marked `nearest` (note `no_budget_fit`); if nobody there
   has set fees, those lawyers without a budget check (note `no_fee_info`).
3. **Order**: rating (highest first, unrated last), then the next free weekly
   slot in Cairo time (time off is skipped), then the lawyer id, so the order never changes between
   calls. Nearest matches are ordered by how close their fee is first.

Only the approved snapshot is read (409 before approval). Lawyers who already
declined this intake, or let it expire, are left out (the client may still send
to the second kind directly). The response has `ranking_rule` (Arabic,
for the screen), `notes` (`code` + `message_ar`) and `lawyers` (the
`GET /client/lawyers` fields plus `rating`, `within_budget`, `nearest` and
`explanation`).

Both lists carry `verified` (SCRUM-551). It is always `true` today, since only
verified lawyers are listed, but the lawyer card shows its "موثّق" badge from
this field and never assumes it.

`explanation` (SCRUM-353) is one Arabic line built from a fixed template in
`services/matching/explanation.py`, from the lawyer's profile only: niche
label, fees ("وتبدأ في حدود ميزانيتك" or "الأقرب لميزانيتك"), years of experience,
rating, city. A missing field is left out; no LLM and no client text. Example:
"تخصص عمل وعمال، الأتعاب 300–600 ج.م وتبدأ في حدود ميزانيتك، خبرة 8 سنوات،
التقييم 4.5 من 5، في القاهرة".
Tests: `test_matching_rules`, `test_matching_explanation`,
`test_matching_integration`. The screen still
uses `GET /client/lawyers`; switching it is SCRUM-611.

### Admin evaluation screens (SCRUM-438, SCRUM-439)

An admin signs in and lands on `/admin`. Run history (`/admin/eval`) calls
`GET /admin/eval/runs`; one run's results (`/admin/eval/{id}`) call
`GET /admin/eval/runs/{id}` (404 if there is no such run). Both are admin only
(403 for clients and lawyers) and read the JSON files the eval scripts save in
`EVAL_RESULTS_DIR` (`rag_prompt_eval.py` and `eval_security.py` runs). They
return metrics only: no system prompts, attack texts or per-case outputs. The
backend image ships the files in `backend/data/eval/results`; a new run shows
up after it is committed and the image is rebuilt. Tests:
`test_admin_eval_results`.

## 2. What deployment must configure (SCRUM-441)

The two halves only talk to each other when all of these are set. Each one,
if missed, breaks the demo without an obvious error:

| Setting | Where | Why it matters |
|---------|-------|----------------|
| `NEXT_PUBLIC_API_URL` | frontend build | **If missing, the frontend silently runs in browser-only practice (mock) mode.** Logins, intakes and requests then live in one browser's storage and never reach the backend. Set it at **build** time (it is baked into the Next.js bundle). |
| `CORS_ORIGINS` | backend | JSON list that must include the deployed frontend origin, e.g. `'["https://tawkeel.example"]'`. The default only allows `localhost:3000`, so the browser blocks every call from the deployed site. |
| `TRUSTED_PROXY_HOPS` | backend | `1` on Render, and on a VPS behind one nginx. If missed, every visitor counts as the proxy's IP and shares one login and guest limit. Check it after deploying ([how](configuration.md#client-ip-behind-a-proxy)). |
| `LLM_PROVIDER=ollama`, `LLM_MODEL`, `LLM_API_BASE` | backend | The default provider is `mock`: the assistant and intake agent give canned answers. |
| `EMBEDDING_MODEL`, `EMBEDDING_API_BASE` | backend | Needed for search; without it every question ends in "no reliable source". |
| `RETRIEVAL_MIN_SCORE` | backend | Calibrated value (`.env.example` suggests `0.43`, measured on Law 14/2025; use `scripts.measure_retrieval`). On a database that still has Law 12/2003, keep `0.40` until step 3 below has run. |
| `JWT_SECRET_KEY`, `DATABASE_URL` | backend | Required to start at all. |

`docker-compose.yml` currently only passes the database, JWT and rate-limit
settings to the backend, and has **no frontend or Ollama service**. Deployment
needs those added, or set some other way.

On a VPS, keep the backend's port on loopback (`127.0.0.1:8000:8000`, as in
`docker-compose.yml`) and expose only the proxy: ports published by Docker bypass
`ufw` and iptables `INPUT` rules ([details](configuration.md#client-ip-behind-a-proxy)).

**Data, with no manual database edits.** Run these once on the deployed database, in order:

1. Nothing to run for the tables: the backend container applies migrations when it starts ([setup.md](setup.md)).
2. `uv run python -m scripts.seed --demo`, with `DEMO_PASSWORD` set: creates the demo client and three **verified** lawyers, but no admin (see [demo-scenario.md](demo-scenario.md)). Never plain `scripts.seed`: its password is published in this repository, so it refuses a database that isn't local.
3. `uv run python -m scripts.load_corpus`: loads Labour Law 14/2025 with its embeddings, and removes the repealed Law 12/2003 if it is there. **On a database that has 12/2003, run it before the new backend goes live, or together with it:** the default `RETRIEVAL_MIN_SCORE` (0.43) was measured on 14/2025, and questions that 12/2003 answers scored from 0.43 up, so some could be refused. If it can't run in time, set `RETRIEVAL_MIN_SCORE=0.40` on the backend, and remove it after the load.
4. Optional: `uv run python -m scripts.warm_answer_cache` pre-answers the suggested questions, so the demo doesn't wait 25–30 s on a CPU.

### Guest data cleanup (SCRUM-541)

Guest sessions end after 30 idle minutes or 24 hours (SCRUM-538), but their
data is only deleted when the cleanup command runs, at least
`GUEST_CLEANUP_GRACE_MINUTES` (default 5, minimum 5) after that by the
database's clock, the same clock the API uses for guest sessions. **Schedule it every 15
minutes**; without it, guest chats are never deleted.

- In the backend image: `python -m scripts.cleanup_guests` (the image has no
  `uv`; its virtualenv is on `PATH`).
- From a checkout, in `backend/`: `uv run python -m scripts.cleanup_guests`.
- `--dry-run` only reports what would be deleted. `--batch-size N` overrides
  `GUEST_CLEANUP_BATCH_SIZE`.

It needs the **same environment as the backend** (it loads the same settings,
so `DATABASE_URL`, `JWT_SECRET_KEY` and the other required keys must be set).
It logs one line of counts and the duration, and exits with code 1 on failure
so the scheduler marks the run failed. Two runs at once are safe (each skips
the sessions the other has locked), but a lock that stops runs piling up is
still recommended. Each session is deleted in its own transaction; one lost to
a deadlock is logged, counted as `failed=` and left for the next run, and the
exit code stays 0.

Each run also deletes redaction mappings older than the grace margin whose
conversation no longer exists (`orphan_mappings=` in the log line): an answer
still in progress can store one after its chat was deleted.

**Render Cron Job.** Create a Cron Job service from the same image as the
backend (same repository, `backend/Dockerfile`, repository root as the build
context):

| Field | Value |
|-------|-------|
| Schedule | `*/15 * * * *` (Render schedules are in UTC; every 15 minutes is the same in any timezone) |
| Docker Command (under Advanced) | `python -m scripts.cleanup_guests` |
| Environment | link the backend's environment group |

Keep `MIGRATION_DATABASE_URL` out of that shared group: every service linked to it
would get the table owner's URL. Set it on the backend service alone.

Render cron jobs are paid (at least $1 a month per cron job; no free
instance type). Render waits for a run to finish before starting the next
one, so no lock is needed there.

**Linux VPS (crontab).** Use `flock -n` so a run that is still going makes the
next one skip instead of piling up. This uses the repository's `docker compose`
setup. The container gets only the variables listed under the `app` service in
`docker-compose.yml` (the four `GUEST_*` settings are there), with their values
from `.env`; anything else in `.env` is not passed on. The job doesn't migrate, so
`-e MIGRATION_DATABASE_URL=` keeps the table owner's URL out of it:

```cron
*/15 * * * * cd /srv/tawkeel && flock -n /tmp/tawkeel-guest-cleanup.lock docker compose run --rm --no-deps -e MIGRATION_DATABASE_URL= app python -m scripts.cleanup_guests >> /var/log/tawkeel-guest-cleanup.log 2>&1
```

Without Docker, from a checkout, loading the backend's env file first, without the
table owner's URL (cron
has a minimal `PATH`, so give `uv`'s full path):

```cron
*/15 * * * * flock -n /tmp/tawkeel-guest-cleanup.lock sh -c 'set -a; . /srv/tawkeel/.env; set +a; unset MIGRATION_DATABASE_URL; cd /srv/tawkeel/backend && exec /usr/local/bin/uv run python -m scripts.cleanup_guests' >> /var/log/tawkeel-guest-cleanup.log 2>&1
```

Replace `/srv/tawkeel` with the checkout path. Check the log for the
`Guest cleanup done:` line, or run once by hand with `--dry-run`.

> **⚠️ Render free plan and the January demo.** A **free Render Postgres
> database is deleted 30 days after it is created** (it stops working at 30
> days and its data is removed after a further 14-day grace period; no
> backups). A **free Render web service sleeps after 15 minutes without
> traffic**, and the first request after that waits for it to start again. For
> the demo, create the database less than 30 days before it (or use a paid
> plan) and open the site a few minutes before presenting.

## 3. Gaps and risks found

| # | Finding | Impact | Suggested owner / action |
|---|---------|--------|--------------------------|
| G1 | Frontend falls back to mock mode when `NEXT_PUBLIC_API_URL` is unset, with no warning | The demo can *look* fine while using no backend at all | SCRUM-441: set it; consider a visible "practice mode" banner |
| G2 | `docker-compose.yml` lacks the frontend, Ollama, and the LLM/embedding/CORS settings | Deploying with it as-is gives a mock assistant and CORS failures | SCRUM-441 |
| G3 | Answers take 25–30 s on a CPU (README) | Slow live demo | Warm the answer cache; demo the suggested questions |
| G4 | A database loaded before #567 still has the repealed Labour Law 12/2003 | The assistant can cite a repealed law | Run `load_corpus` once: see [demo-scenario.md](demo-scenario.md) |
| G5 | The backend has `GET /client/cases`, but no client screen uses it | After accepting, the **client** sees the status "accepted" but no case page; the case is lawyer-side only | Team decision: is a lawyer-side case enough for January? |
| G6 | Frontend still labels the legacy status `pending` | Harmless; the backend never sends it now | Can be removed later |
| ✅ | Retrieval confidence used the farthest chunk (SCRUM-326) | Was inverted | **Fixed on `main`**: now `1 − nearest distance` |

## 4. Contract tests

`backend/tests/test_frontend_contract.py` runs with the normal backend suite
(`uv run pytest`) and in CI. It reads the backend's OpenAPI description, so it
needs no database, and checks:

- every call the frontend makes exists, with the expected method and success status;
- every body field and query parameter the frontend sends is accepted;
- every response field the frontend reads is returned (nested, e.g. `request.lawyer_id`, `fields.*.status`);
- every API path written in a frontend file that uses `API_URL` is listed in the test's `FRONTEND_CALLS`, so a new call can't skip the contract;
- shared values match: intake fields and their order, niches, urgency values, request statuses, summary length limits.

**When you change a call** on either side, update `FRONTEND_CALLS` in the same
pull request. A failure names the frontend file and the missing field or route.
The rules behind each call (409/404/403, ownership, audit) stay in the
behaviour tests listed in section 1.

## 5. Order of work

1. **SCRUM-440** (this): plan and contract tests merged, CI green.
2. **SCRUM-441**: deploy the backend and frontend with the settings in section 2; run the data steps; log in as an admin and check `GET /v1/admin/health/ready` on the deployed URL (the public `/health/ready` only says ready or not, from a check the backend runs every minute).
3. **SCRUM-442**: walk through every row of section 1 on the deployed site, as a client and as a lawyer. Also check the negative paths:
   - approving after an edit you haven't saved;
   - sending before approval;
   - choosing another lawyer after a decline;
   - opening another client's request (should show "not found").

   File bugs against the owner of the failing step.
