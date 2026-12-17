# Authentication

Back to the [README](../README.md).

## Authentication API

All authentication endpoints use the `/auth` prefix. Argon2 password hashing and synchronous SQLAlchemy work execute in FastAPI's threadpool.

### Register: `POST /auth/register`

Creates a client or lawyer account. Self-registration as admin is rejected. Registration validates email with `EmailStr`, trims surrounding whitespace, lowercases it, and canonicalizes internationalized domains; equivalent Unicode and punycode forms identify the same address. Invalid and reserved-domain registration addresses remain rejected. Duplicate canonical emails return `409 Conflict`. Passwords must be 8–128 characters. Passwords are excluded from schema representations and are never included in authentication validation responses.

```sh
curl -sS -X POST http://localhost:8000/auth/register \
  -H 'Content-Type: application/json' \
  -d '{"email":"client@example.com","password":"ExamplePassword123!","full_name":"Ahmed Mansour","role":"client"}'
```

Successful registration returns `201 Created` with the public user fields (`id`, `email`, `full_name`, `role`, `created_at`); password and password hash are omitted.

### Login: `POST /auth/login`

Login uses the same canonical email normalization as registration and the limiter key. It trims surrounding whitespace, lowercases the address, and canonicalizes internationalized domains such as Unicode and punycode forms. It must be non-empty and no more than 320 characters. Login does not apply deliverability or special-use domain rejection, so seeded `.test` users can sign in. Registration retains strict `EmailStr` validation.

Login passwords must contain 1–128 characters. A longer password returns `422` before limiter checks, database queries, or Argon2 verification, and authentication validation errors do not include submitted values. These `422` validation responses do not count as login failures. The API does not enforce a total request-body size limit; deployments should set an appropriate limit at their HTTP server or proxy.

Unknown email and incorrect password both return the same `401 Unauthorized` response. Unknown-user logins perform a dummy Argon2 verification. Successful login returns a signed JWT and `Cache-Control: no-store`.

```sh
curl -sS -o /dev/null -w '%{http_code}\n' -X POST http://localhost:8000/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"client@example.com","password":"ExamplePassword123!"}'
```

### Current user: `GET /auth/me`

Requires an `Authorization: Bearer <access-token>` header. The HTTP scheme is case-insensitive, so lowercase `bearer` is accepted. Missing, expired, malformed, or invalid tokens return `401 Unauthorized`.

```sh
ACCESS_TOKEN="$(curl -sS -X POST http://localhost:8000/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"client@example.com","password":"ExamplePassword123!"}' \
  | python -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')"
curl -sS http://localhost:8000/auth/me -H "Authorization: Bearer $ACCESS_TOKEN"
```

Authentication request validation errors return `422` with only each error's `loc`, `msg`, and `type`. Submitted values, including passwords, are omitted. This custom response applies only under `/auth/`; other paths retain FastAPI's default validation response.

## Tokens and password hashing

- JWT algorithm: `HS256`; the decoder allow-list is exactly `HS256`, and required claims are `sub`, `iat`, and `exp`.
- Claims also include a unique `jti`. User role is read from the database on each protected request rather than embedded in the token.
- Access-token lifetime defaults to 30 minutes and is bounded from 1 to 1440 minutes.
- Argon2 hashes use the library defaults and are re-hashed on login when parameters need upgrading.

## Login brute-force protection

Login atomically checks the request's direct client IP and canonical email key and reserves one attempt against both before accessing the database or running Argon2 verification. Reservations count toward both limits while authentication is in progress. Incorrect-password and unknown-email responses, and exceptions after reservation, keep the reservation as a failure. A successful login releases only its own IP reservation and clears completed failures for that email; other in-flight reservations remain counted. Registration is not rate limited. Invalid request bodies, including passwords longer than 128 characters, are rejected with `422` before the limiter and do not count as failures.

A blocked request returns the same `429` body for either key, with `Retry-After` set to the longest remaining wait and `Cache-Control: no-store`; blocked attempts do not reserve or extend the window. Concurrent in-flight attempts count toward the limits, so more simultaneous login attempts from one IP than its configured IP limit can receive `429` even when some credentials are valid. This can affect users behind a shared NAT or proxy.

The defaults are 20 failures per IP, 5 per email, and a 900-second sliding window. The four `LOGIN_RATE_LIMIT_*` settings in the table above can override these defaults. The in-memory store is thread-safe and bounded to 10,000 keys, retaining at most 100 failure or in-flight reservation timestamps per key. When full, it evicts the least recently active key that is not currently blocked; active blocks are preserved while any unblocked or expired key can be evicted. If every tracked key is actively blocked, new keys fail closed with `429` until an existing block expires. Restarting the app clears counters. The Docker image currently starts one Uvicorn worker; each additional worker or replica would have separate counters, so this protection is process-local rather than global.

The limiter uses `request.client.host` and intentionally ignores forwarded IP headers. Behind a reverse proxy, users may share the proxy's address and therefore the IP limit. Per-email blocking can also be abused to temporarily deny a victim's login. Recommendations for a public deployment include trusted proxy configuration, progressive delays, CAPTCHA, combined per-IP-and-email keys, and alerts for repeated blocks; none are implemented here.

## Auth review status

The hashing and token-expiry review findings were addressed and independently re-verified in earlier passes; this task adds brute-force limiting. Passwords use Argon2id with the library defaults, login checks for re-hashing, unknown accounts receive a dummy verification, and login passwords are capped at 128 characters. `test_password_hash_and_verify_round_trip` and `test_unknown_user_login_calls_dummy_password_verification` in `backend/tests/test_auth_security.py` cover hashing and dummy verification. The earlier review verified re-hashing on login; the current suite has no dedicated re-hash regression test. The 128-character cap is defined in `backend/app/auth/schemas.py`.

JWT decoding pins `HS256` and requires `sub`, `iat`, and `exp`. Injected-time expiry, algorithm allow-list, and missing-exp tests are in `backend/tests/test_auth_security.py`. `/auth/` validation errors redact submitted values and retain field details; `test_auth_validation_errors_redact_passwords_and_keep_field_details` in `backend/tests/test_auth_integration.py` covers that behavior. Limiter unit and PostgreSQL integration tests are in `backend/tests/test_rate_limit.py` and `backend/tests/test_auth_integration.py`. These checks do not amount to an external security audit.

## Guest access (SCRUM-538)

Guests use the legal assistant without an account. The code is in `backend/app/guest/` (routes and dependencies) and `services/guest/` (sessions and deletion).

**Credential.** `POST /guest/session` returns an opaque bearer token, `gst_` followed by 32 random bytes from `secrets`. The frontend sends it as `Authorization: Bearer gst_…`, like a user token. It is not a cookie: the frontend calls the API from another origin, and the API is bearer-only (`allow_credentials=False`, no CSRF protection). The database stores only the token's SHA-256, the SHA-256 of the browser's `device_id` (for the per-device AI limit) and no IP address. It replaces the SCRUM-491 guest JWT, which was signed with `JWT_SECRET_KEY` like user tokens. A guest token is not a JWT, so `get_current_user` cannot decode it, and a user JWT never matches a stored guest hash.

**Lifetime.** A session ends after `GUEST_SESSION_TTL_SECONDS` (24 h) or `GUEST_SESSION_IDLE_MINUTES` (30) without a request, whichever comes first. Any guest route then answers `401` with `{"detail": {"code": "guest_session_invalid", "message_ar"}}`, the same for a missing, unknown, tampered, expired or idle token. `last_active_at` is written at most once a minute per session. **Frontend on a guest 401:** forget the token and the local chat, start a new session (`POST /guest/session`, then the notice again), and tell the user that the previous chat expired.

**Notice.** Before the first question the guest accepts the guest notice (`GET /legal/guest_notice`) with `POST /guest/notice {"version"}`. The session stores the version, the text's SHA-256 and the time. Without the current version the chat answers `403 notice_required`. The current text `guest-notice-2026-12-v1` is a **DRAFT — PENDING LEGAL REVIEW** (`DRAFT_PENDING_LEGAL_REVIEW` in `services/legal/registry.py`); the approved text will be `v2`, and every guest accepts it again.

**Chat.** `POST /guest/chat` and `/guest/chat/stream` take the same body and return the same answer as `/client/chat`: `services.rag.chat.ask`/`ask_stream`, the same redaction scope per conversation, and usage metered under `guest_session_id`. A guest conversation has `guest_session_id` set and `user_id` NULL (a check constraint allows exactly one owner); moving it into an account later (SCRUM-544) is one UPDATE of those two columns. Checks before a question, in order: session (401), SCRUM-491 per-IP and per-device AI limit (429), notice (403), then the quota hook `app/guest/quota.py::enforce_guest_question_quota` for SCRUM-490, all before the question is saved.

**Isolation.** Guests read only their own session's conversations; any other id is `404`, like one that does not exist. Every user route rejects a guest token with `401`/`403`: `test_every_user_route_rejects_a_guest_token` calls each documented non-public route (49 today) with one. Guest routes reject user tokens. Admins can still open any conversation through the existing admin rule in `verify_conversation_ownership`.

**Deletion.** `services/guest/deletion.py::delete_guest_session_data(session_id, db)` deletes the session; its conversations and messages go by `ON DELETE CASCADE`, its redaction mappings are deleted explicitly (they have no foreign key), and its `llm_usage` rows are kept with `guest_session_id` set to NULL, because the monthly team budget is summed from them and they hold no text. SCRUM-541's job, `scripts.cleanup_guests`, calls it for sessions past either limit; scheduling is in [integration-plan.md](integration-plan.md#guest-data-cleanup-scrum-541).

| Endpoint | Credential | Body | Response |
|---|---|---|---|
| `POST /guest/session` | none (Turnstile when enabled) | `{"device_id", "captcha_token"?}` | `201 {"guest_token", "token_type": "bearer", "expires_in", "idle_timeout_seconds", "notice": {"version", "accepted"}}`; `403 captcha_failed`; `429 rate_limited` |
| `GET /guest/session` | guest | | `{"expires_at", "last_active_at", "idle_timeout_seconds", "notice"}` |
| `POST /guest/notice` | guest | `{"version"}` | as `GET /guest/session`; `409 stale_version` |
| `POST /guest/chat` | guest + notice | `{"question", "conversation_id"?}` | as `POST /client/chat` |
| `POST /guest/chat/stream` | guest + notice | as above | as `POST /client/chat/stream` (NDJSON) |
| `GET /guest/conversations` | guest | | `[{"id", "type", "created_at"}]` |
| `GET /guest/conversations/{id}` | guest | | one conversation; `404` if not this session's |

Known limitations: the guest rate limits are in memory per process (as for login); the session's absolute lifetime is not extended by activity.

## Limitations and excluded work

The current authentication scope does not include refresh tokens or revocation, email verification or password reset, or lawyer onboarding/profile management.

The health route is a repository setup check, not a product API contract.

## Auth task conventions and limitations (`<JIRA-KEY>`)

The auth implementation uses JWT access tokens with PyJWT, Argon2id password hashing, synchronous SQLAlchemy with Psycopg 3, and routes under `/auth/*` without an API version prefix. It uses standard HTTP status codes and the standard `Authorization: Bearer <token>` header. Refresh tokens, email verification, and password reset remain out of scope for `<JIRA-KEY>`.
