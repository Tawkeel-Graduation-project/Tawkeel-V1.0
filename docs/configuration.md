# Configuration

Back to the [README](../README.md). Copy `.env.example` to `.env`; it documents every setting with comments.

Settings are loaded from environment variables or the root `.env` file:

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | Required | PostgreSQL URL used by the app and migration/seed scripts |
| `MIGRATE_ON_START` | `true` | Container only: check the settings, then apply pending database migrations before the app starts. `false`, `0`, `no` or `off` skips them; any other value than those and `true`, `1`, `yes`, `on` stops the container ([setup.md](setup.md#database-migrations-and-seed-data)) |
| `MIGRATION_DATABASE_URL` | `DATABASE_URL` | Optional. PostgreSQL URL used only by Alembic, for a user that owns the tables. Without it, the `DATABASE_URL` user must own them. The app process doesn't get it, but `docker inspect` and `docker exec` show it: for production use a one-shot migrate service or a secret file ([setup.md](setup.md#database-user-for-migrations)) |
| `CONTAINER_DATABASE_URL` | Built from `POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB` | Compose only: the `DATABASE_URL` that `docker-compose.yml` gives the app container, with host `db:5432`. Set it to connect as a restricted user; then set `CONTAINER_MIGRATION_DATABASE_URL` to the owner too, or migrations fail. `DATABASE_URL` itself is for commands on the host and is not passed on |
| `CONTAINER_MIGRATION_DATABASE_URL` | Empty | Compose only: the `MIGRATION_DATABASE_URL` that `docker-compose.yml` gives the app container, with host `db:5432`. `MIGRATION_DATABASE_URL` itself is for commands on the host (`localhost`) and is not passed on |
| `MIGRATION_LOCK_TIMEOUT` | `90s` | How long a starting container waits for another one that is migrating, as a PostgreSQL duration (`90s`, `5min`). Never longer than `MIGRATION_DEADLINE_SECONDS` |
| `MIGRATION_DEADLINE_SECONDS` | `150` | All the time a starting container may spend waiting, for the database to accept connections and for locks, over every attempt to migrate. Keep it shorter than the healthcheck's `start_period` (180s in `docker-compose.yml`) |
| `ALLOW_UNKNOWN_DB_REVISION` | `false` | `true` lets the app start when the database is at a migration this version doesn't know. Only for a rollback or after a failed deploy, once you checked that the old code works with the newer tables ([setup.md](setup.md#rolling-back-to-an-older-image)) |
| `DEMO_PASSWORD` | Only for the demo scripts | Password of the demo accounts, read by `scripts.seed --demo` and `scripts.reset_demo` from the shell; the backend doesn't use it. Never commit it |
| `ALLOW_DEV_SEED` | Only for `scripts.seed` | `1` lets the development seed run, on a local database only. Set it for the one command, not in `.env` ([setup.md](setup.md)) |
| `JWT_SECRET_KEY` | Required | At least 32 characters, at least 8 distinct characters, no edge whitespace, and not a `replace_with...` placeholder |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `30` | Token lifetime from 1 to 1440 minutes |
| `REFRESH_TOKEN_EXPIRE_DAYS` | `14` | A refresh token expires after this many days; each refresh starts it again (1 to 90) |
| `REFRESH_TOKEN_MAX_FAMILY_DAYS` | `30` | Days after a login when its session ends, however often it was refreshed (1 to 365) |
| `REFRESH_REUSE_GRACE_SECONDS` | `30` | A used refresh token presented again this soon, while its replacement is unused, is refused without revoking the session (0 to 300; `0` always revokes) |
| `REFRESH_RATE_LIMIT_IP_MAX_FAILURES` | `60` | Refused `POST /auth/refresh` requests per client IP in the window (1 to 10000; in memory, per process). Successful ones don't count |
| `REFRESH_RATE_LIMIT_PER_FAMILY` | `10` | Successful refreshes per session (token family) in the window (1 to 1000; in memory, per process) |
| `REFRESH_RATE_LIMIT_WINDOW_SECONDS` | `900` | Window of both refresh limits, from 1 to 86400 seconds |
| `LOGIN_RATE_LIMIT_IP_MAX_FAILURES` | `20` | Failed logins per client IP in the sliding window, from 1 to 100 |
| `LOGIN_RATE_LIMIT_EMAIL_MAX_FAILURES` | `5` | Failed logins per normalized email in the sliding window, from 1 to 100 |
| `LOGIN_RATE_LIMIT_WINDOW_SECONDS` | `900` | Sliding-window duration, from 1 to 86400 seconds |
| `LOGIN_RATE_LIMIT_MAX_TRACKED_KEYS` | `10000` | Maximum in-memory IP and email keys per process; bounded from 1 to 10000 |
| `CREDITS_ACCOUNT_MONTHLY` | `30` | 0–10000. Free legal-chat questions per account per Cairo month: the first question of a month brings the balance up to this (it doesn't accumulate). See `docs/credits.md` |
| `CREDITS_GUEST_GRANT` | `3` | 0–100. Free questions for one guest session, granted once |
| `EMAIL_PROVIDER` | `console` | `console` logs each email instead of sending it (development only; refused when `APP_ENV=production`), or `resend` |
| `RESEND_API_KEY` | unset | **Secret.** Required when `EMAIL_PROVIDER=resend` (the app refuses to start without it). Never logged or returned |
| `EMAIL_FROM` | `Tawkeel <onboarding@resend.dev>` | Sender of account emails. The `resend.dev` address only delivers to the Resend account owner; use a verified domain for real users |
| `FRONTEND_URL` | `http://localhost:3000` | Base of the emailed links (`/verify-email?token=…`, `/reset-password?token=…`). With `APP_ENV=production` it must be `https` and not localhost, or the app refuses to start |
| `EMAIL_VERIFICATION_TOKEN_TTL_HOURS` | `24` | Verification link lifetime, 1 to 168 hours |
| `PASSWORD_RESET_TOKEN_TTL_MINUTES` | `30` | Reset link lifetime, 5 to 120 minutes |
| `EMAIL_RATE_LIMIT_PER_EMAIL` / `EMAIL_RATE_LIMIT_PER_IP` / `EMAIL_RATE_LIMIT_WINDOW_SECONDS` | `3` / `10` / `3600` | Requests to `forgot-password` and `resend-verification` per email and per client IP in the window (in memory, per process). `verify-email` and `reset-password` together get the same per-IP limit in their own window |
| `APP_ENV` | `development` | Runtime environment name. `production` adds HSTS and refuses `EMAIL_PROVIDER=console` and a localhost or non-`https` `FRONTEND_URL` |
| `TRUSTED_PROXY_HOPS` | `0` | Reverse proxies in front of the app that append to `X-Forwarded-For` (0 to 10). The client IP is the Nth entry from the right; `0` ignores the header. **Must be set behind a proxy**, see [Client IP behind a proxy](#client-ip-behind-a-proxy) |
| `LOG_LEVEL` | `INFO` | Application log verbosity |
| `SENTRY_DSN` | unset | Address of the Sentry or GlitchTip project that receives errors, without personal data (`docs/monitoring.md`). Unset: tracking is off and nothing is sent |
| `SENTRY_ENVIRONMENT` | `APP_ENV` | Environment name on each error report |
| `SENTRY_RELEASE` | unset | Deployed version on each error report, for example the git commit |
| `LLM_PROVIDER` | `mock` | `mock`, `ollama` / `local` for an Ollama or other OpenAI-compatible server, or `openai` |
| `LLM_MODEL` | `tawkeel-legal-v1` | Model name, for example `qwen2.5:3b` |
| `LLM_API_BASE` | unset | Model server URL, for example `http://localhost:11434` |
| `LLM_TIMEOUT_SECONDS` | `120` | Per call to a local model |
| `LLM_MAX_ATTEMPTS` / `LLM_RETRY_BACKOFF_SECONDS` | `3` / `0.5` | `openai` only: tries on 429, 5xx, network errors and timeouts (never on 400/401), waiting 0.5 s, 1 s, … or the server's `Retry-After` |
| `OPENAI_API_KEY` | unset | **Secret.** Required when `LLM_PROVIDER=openai` or `EMBEDDING_PROVIDER=openai` (the app refuses to start without it). Never logged or returned. For a restricted key also allow **Models: Read**, so the readiness check can verify the model ([setup.md](setup.md#configure-and-run-locally)) |
| `OPENAI_MODEL` | `gpt-6-luna` | OpenAI model name; `LLM_PRICES` needs a price for it. Empty: the app refuses to start with `openai`. OpenAI retires models (`gpt-4o-mini` stops on 14 January 2027), so check its [deprecations page](https://developers.openai.com/api/docs/deprecations) before a release |
| `OPENAI_REASONING_EFFORT` | `none` | Sent as `reasoning_effort`; `temperature` is then left out, because reasoning models can refuse it. Set it empty for a model without reasoning (temperature is sent again) |
| `OPENAI_API_BASE` | `https://api.openai.com` | OpenAI URL |
| `OPENAI_TIMEOUT_SECONDS` | `30` | Per attempt |
| `OPENAI_TOTAL_DEADLINE_SECONDS` | `60` | Whole call, all attempts and waits. An attempt that can't finish in time is not started (timeout), and a `Retry-After` that doesn't fit fails at once (rate limited) |
| `LLM_ALLOW_UNREDACTED` | `false` | **Development only.** With `openai`, client text must pass a redaction filter; with none registered the app refuses to start. `true` sends text unredacted and logs a warning |
| `LLM_FALLBACK_PROVIDER` | unset | `local` (or `ollama`): with `LLM_PROVIDER=openai`, answer with the local model (`LLM_MODEL` at `LLM_API_BASE`) when OpenAI is down, rate limited, over the monthly budget or misconfigured (SCRUM-487, see `docs/ai.md`). It gets unredacted client text, so `LLM_API_BASE` must then be `localhost` or a loopback/private IP (not a hostname), or the app refuses to start. Unreachable at startup: a warning only |
| `LLM_FALLBACK_FAILURE_THRESHOLD` | `3` | Consecutive OpenAI failures that open the circuit breaker |
| `LLM_FALLBACK_FAILURE_WINDOW_SECONDS` | `60` | ... counted within this many seconds |
| `LLM_FALLBACK_COOLDOWN_SECONDS` | `60` | How long OpenAI is skipped once the breaker opens; then one call probes it |
| `REDACTION_ENCRYPTION_KEY` | Required with redacted `openai` | **Secret.** At least 32 characters (not a `replace_with...` placeholder, distinct from `JWT_SECRET_KEY`; no fallback). Encrypts stored redaction mappings; required at startup when `LLM_PROVIDER=openai` and `LLM_ALLOW_UNREDACTED=false` |
| `REDACTION_HMAC_KEY` | Required with redacted `openai` | **Secret.** At least 32 characters (not a `replace_with...` placeholder, distinct from `JWT_SECRET_KEY`; no fallback). Computes HMAC lookup keys for normalized redaction values; required at startup when `LLM_PROVIDER=openai` and `LLM_ALLOW_UNREDACTED=false` |
| `VERIFICATION_ENCRYPTION_KEY` | Required for ID verification storage | **Secret.** At least 32 characters (not a `replace_with...` placeholder, distinct from `JWT_SECRET_KEY`; no fallback). Encrypts lawyer verification ID cards and selfies at rest |
| `VERIFICATION_STORAGE_DIR` | `.verification_docs` | Directory outside web roots where encrypted lawyer verification documents are stored |
| `VERIFICATION_REJECTED_RETENTION_DAYS` | `14` | 1–90. Days a rejected lawyer's images are kept so they can replace only the bad one; then `scripts.purge_verification_documents` deletes them (see `docs/verification.md`) |
| `BACKUP_DIR` | unset (`/backups` in Compose) | An existing folder for the encrypted backups, best on another disk. Only the backup scripts read the `BACKUP_*` values (see `docs/backups.md`) |
| `BACKUP_PUBLIC_KEY` | unset | The age **public** key (`age1...`) that backups are encrypted for. Not a secret. The private key never goes on the server or in `.env` |
| `BACKUP_RETENTION_DAYS` | `14` | 1–365. Older backups are deleted, only after a new one succeeds |
| `EVAL_RESULTS_DIR` | `backend/data/eval/results` (`/app/data/eval/results` in the image) | Saved evaluation runs (`*.json` from the eval scripts) shown on the admin evaluation screens. A missing folder shows no runs |
| `EMBEDDING_PROVIDER` | `ollama` | `ollama`, or `openai` with `OPENAI_API_KEY` and `OPENAI_API_BASE` (the question is redacted first, so the redaction keys are required too). After changing it, run `load_corpus --replace` ([ai.md](ai.md#online-model-openai)) |
| `OPENAI_EMBEDDING_MODEL` | `text-embedding-3-small` | With `EMBEDDING_PROVIDER=openai`. Must support the `dimensions` parameter: vectors are requested with 1024 values |
| `EMBEDDING_MODEL` | `snowflake-arctic-embed2` | Ollama embedding model (1024 dimensions) |
| `EMBEDDING_API_BASE` | `LLM_API_BASE` | Embedding server URL |
| `RAG_CHAT_TOP_K` | `3` | Articles the chat reads per question |
| `RAG_CHAT_MAX_CLAIMS` | `3` | Most sentences per chat answer |
| `RAG_CHAT_SOURCE_CHARS` | `1000` | Characters of each article's own text the model reads. Our notes on the article («ملاحظة: …») are added whole on top |
| `RETRIEVAL_MIN_SCORE` | `0.40` | Minimum confidence to answer (calibrated, see above) |
| `RAG_REPAIR_ANSWERS` | `false` | Regenerate answers that cite unknown articles |
| `RAG_ANSWER_CACHE` / `RAG_ANSWER_CACHE_PATH` | `true` / `.cache/rag_answers.json` | Saved answers for repeated questions |
| `MODEL_WARMUP` | `true` | Load the models and read the chat prompt at startup |
| `INTAKE_MAX_QUESTIONS` | `15` | Question cap for the intake agent |
| `INTAKE_ABANDON_AFTER_HOURS` | `24` | Idle time before an intake counts as abandoned |
| `REQUEST_EXPIRE_AFTER_HOURS` | `48` | 1–720. Hours a lawyer has to answer a request; then `scripts.expire_requests` closes it (see `docs/request-expiry.md`). **Noura still has to confirm 48** |
| `REQUEST_LIMIT_PER_LAWYER` | `3` | 1–1000. Requests a client can send to the same lawyer in 24 hours, then 429 (see `docs/request-expiry.md`) |
| `REQUEST_LIMIT_PER_CLIENT` | `10` | 1–1000. Requests a client can send to all lawyers in 24 hours, then 429 |
| `GUEST_SESSION_TTL_SECONDS` | `86400` | Absolute lifetime of a guest session (60 s to 7 days) |
| `GUEST_SESSION_IDLE_MINUTES` | `30` | A guest session ends after this many minutes without a request (5 to 1440); SCRUM-541 deletes ended sessions |
| `GUEST_CLAIM_USER_MAX_FAILURES` | `20` | Failed `POST /guest/claim` requests per signed-in user in `GUEST_RATE_LIMIT_WINDOW_SECONDS` (900) (1 to 1000; in memory, per process). Successful ones don't count |
| `GUEST_CLEANUP_GRACE_MINUTES` | `5` | The cleanup job deletes a guest session only this many minutes (5 to 120; less is rejected at startup) after it expires or reaches the idle limit, by the database's clock, so a session in use is never deleted mid-request |
| `GUEST_CLEANUP_BATCH_SIZE` | `100` | Due guest sessions the cleanup job looks up at a time (1 to 5000); each is deleted in its own transaction. Also the redaction mappings without a conversation deleted per transaction |
| `READINESS_INTERVAL_SECONDS` | `60` | Seconds between two background readiness checks (60 to 3600). `/health/ready` says `not_ready` when the last result is older than three intervals, so a longer interval also notices an outage later. Raise it to save calls, for example on Render's free tier ([setup.md](setup.md#configure-and-run-locally)) |
| `CORS_ORIGINS` | localhost:3000 | Frontend origins allowed to call the API (JSON list) |
| `API_UNVERSIONED_SUNSET` | `2027-02-15` | Planned removal date (`YYYY-MM-DD`) of the API paths without `/v1`, announced in their `Sunset` header; not before 2026-12-25. Nothing is switched off automatically. See [api-versioning.md](api-versioning.md) |
| `POSTGRES_DB` | Required by Compose | Database created by the PostgreSQL service |
| `POSTGRES_USER` | Required by Compose | PostgreSQL user |
| `POSTGRES_PASSWORD` | Required by Compose | PostgreSQL password |
| `POSTGRES_PORT` | Required by Compose | Host port mapped to PostgreSQL |

Generate a suitable signing key with:

```sh
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

## Client IP behind a proxy

The login, account settings, email and guest limits count requests per client
IP. Behind a proxy every connection comes from the proxy, so without this
setting all users share one bucket.

Each proxy appends the address it saw to the right of `X-Forwarded-For`.
Anything further left can be made up by the client. `TRUSTED_PROXY_HOPS` is the
number of proxies in front of the app: with `N`, the client is the `N`th entry
from the **right**, never the leftmost. If there is no such entry, or it is not
an IP address, the connection's own address is used. `app/core/client_ip.py`
does this for every route.

| Deployment | `TRUSTED_PROXY_HOPS` |
|------------|----------------------|
| Local, no proxy | leave unset (`0`: the header is ignored) |
| Render | `1` (check it, below) |
| VPS behind one nginx | `1`, with `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` |

With `1` or more, the app must only be reachable through the proxy. A client
that connects directly could otherwise write the header itself.

**Never publish the app's port on a public interface.** Ports published by
Docker bypass `ufw` and iptables `INPUT` rules, so a firewall rule closing 8000
does not protect `"8000:8000"`. `docker-compose.yml` therefore publishes
`127.0.0.1:8000:8000`: nginx on the same host uses `http://127.0.0.1:8000`, and
so does local development (`http://localhost:8000`). If the proxy runs in the
same Compose project, it can use `http://app:8000` and no published port is
needed. Check from another machine that `http://<server-ip>:8000/health` does
not answer.

**Check it after deploying.** Render does not document how many addresses it
appends. Send a request with a forged header
(`curl -H "X-Forwarded-For: 1.1.1.1" https://<backend>/health`) and read the
address in the backend's access log. Your public IP: correct. An internal or
Cloudflare address: the number is too low, and users share limits. `1.1.1.1`:
the number is too high, and the limits can be avoided; lower it at once.

The image starts Uvicorn with `--no-proxy-headers`, so only this setting
decides. Uvicorn's own handling is on by default and believes the header on
connections from `127.0.0.1`, so pass `--no-proxy-headers` as well when running
it behind a proxy without Docker. Don't use `FORWARDED_ALLOW_IPS="*"`: Uvicorn
then takes the leftmost entry, the one a client can forge.
