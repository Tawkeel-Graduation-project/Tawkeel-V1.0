# API versioning (SCRUM-568)

Back to the [README](../README.md). Story SCRUM-501: the mobile app of the second semester uses the same backend unchanged.

Every API route is served at two paths by the same code:

| Path | Status |
|---|---|
| `/v1/auth/login`, `/v1/client/chat`, … | **Use this one.** Listed in the API docs (`/docs`) |
| `/auth/login`, `/client/chat`, … | Deprecated. Works exactly the same until it is removed after the demo; not listed in the API docs |

New clients (the mobile app) must use `/v1` only.

Both paths share the handlers, authentication, consent checks, rate limits, audit events and error bodies. A token works on both, logging out on one ends it on the other, and requests to both count toward the same limits. The test suite compares the two for every route (`backend/tests/test_api_versioning.py`).

## Not under `/v1`

- `/health` and `/health/ready`: called by the host and by monitoring, not by API clients. The admin details are an API route: `/v1/admin/health/ready`.
- `/docs`, `/redoc`, `/openapi.json`: they describe the API.

`/llm/health` is an admin API route, so it is at `/v1/llm/health`.

## Headers on the old paths

Every response of an unversioned API route, errors included, carries:

```http
Deprecation: @1798156800
Sunset: Mon, 15 Feb 2027 00:00:00 GMT
Link: </v1/auth/login>; rel="successor-version"
```

- `Deprecation` ([RFC 9745](https://www.rfc-editor.org/rfc/rfc9745)): since when the path is deprecated, as a Unix time (25 December 2026). Fixed in `backend/app/core/versioning.py`.
- `Sunset` ([RFC 8594](https://www.rfc-editor.org/rfc/rfc8594)): the planned removal date, from `API_UNVERSIONED_SUNSET` (default `2027-02-15`).
- `Link`: the same path under `/v1`, percent-encoded, without the query string. If the app is served under a prefix (ASGI `root_path`), the prefix is included: `</api/v1/auth/login>`.

Unknown URLs, CORS preflight responses, `/health`, `/health/ready` and the API docs don't carry them, nor does an unhandled `500`.

**Nothing switches off by itself on the sunset date.** Removing the old paths is a code change: delete the second `app.include_router(api, include_in_schema=False)` in `backend/app/main.py`, the middleware and its setting. Do it after the demo, once the frontend has switched. If the plan moves, change `API_UNVERSIONED_SUNSET`.

## Frontend: switching to `/v1` (for Noura, after the demo)

No code change is needed. Every API file adds its path to `NEXT_PUBLIC_API_URL`, so put `/v1` at the end of it, in each environment:

```sh
NEXT_PUBLIC_API_URL=http://localhost:8000/v1
```

1. Change it in `frontend/.env.local` and in the deployment's settings.
2. Restart `npm run dev`; for a deployment, **rebuild**: Next.js puts the value into the build.
3. Check in the browser's network tab that requests go to `/v1/…` and that no response has a `Deprecation` header.
4. Update the example value in `README.md` and `docs/setup.md`.

To go back, remove `/v1` and rebuild. `CORS_ORIGINS` does not change.

Paths inside responses (`consents_url` and `delete_data_url` in `GET /me/account`) are relative to the API base URL and are the same on both paths: add them to `NEXT_PUBLIC_API_URL`, not to the host.

Emailed links (`/verify-email`, `/reset-password`) open the frontend (`FRONTEND_URL`), not the API, so they don't change.

## For backend developers

- Add new routers to `api` in `backend/app/main.py`, not to `app`; they then appear on both paths.
- Never compare `request.url.path` directly: use `api_path(request.scope)` from `app.core.versioning`, which removes the ASGI `root_path` and `/v1`. The handler that hides submitted values in `422` errors depends on it.
- Never put the request path in a rate-limit key.
- Tests that walk every route use `api_operations()` and `MOUNTS` from `backend/tests/api_routes.py`.
