# Account settings API (SCRUM-565)

Story SCRUM-500 (client account settings). Screen: SCRUM-566. For every signed-in role (client, lawyer, admin). Without a token: 401.

| Call | Consent needed | Response |
|---|---|---|
| `GET /me/account` | no | `Account` |
| `PATCH /me/account` | yes (403 `consent_required`, like every consented route) | `Account` |
| `POST /me/password` | no | `Token` |
| `GET /me/consents` (consent history, already on main) | no | the user's accepted terms and privacy versions, newest first |
| `POST /me/delete-data` (already on main) | no | `{password, confirm: "DELETE"}`; signs the user out everywhere |

`GET /me/account` and `POST /me/password` work before the user accepts new terms: they can always see their data and secure their account.

## `Account`

```json
{
  "id": "5b1e…",
  "email": "sara@example.com",
  "full_name": "سارة أحمد",
  "phone": "+201001234567",
  "role": "client",
  "created_at": "2026-12-01T09:00:00.000000Z",
  "consents_url": "/me/consents",
  "delete_data_url": "/me/delete-data"
}
```

`phone` is `null` until set. Only this response carries it: lawyers, clients and notifications never see another user's phone. `delete_data_url` is the same for every role (an admin gets 409 there).

## `PATCH /me/account`

```json
{"full_name": "سارة أحمد", "phone": "010 0123 4567"}
```

Both fields are optional; only the ones sent change. Any other field (`email` included) is 422.

- `full_name`: trimmed, 2–200 characters, no control characters, can't be `null`.
- `phone`: an Egyptian mobile (010, 011, 012, 015), written as `01XXXXXXXXX`, `+201XXXXXXXXX` or `00201XXXXXXXXX`; spaces, dashes and Arabic-Indic digits (`٠١٠…`) are fine. It is stored and returned as `+201XXXXXXXXX`. `null` or `""` clears it. Anything else is 422.

Errors (`detail`):
- 422: the usual validation list (`[{loc, msg, type}]`; the values sent are never echoed).
- 409 `{"code": "verification_locked", "fields": ["full_name"], "message": "…"}`: a lawyer whose verification is `pending` or `approved` can't change their name; the admin checked the ID against it. It is allowed again once `rejected` or `not_submitted`. This is the same lock as `PATCH /lawyer/profile`, on the same name: a lawyer has one name, `users.full_name`, which their profile shows.

The audit log gets `account.updated` with the changed field names only (`{"changed_fields": ["phone"]}`).

### Email: not yet (TODO)

Changing the email needs email verification, which comes with PR #552. Until then the screen should show the email read-only. The API will add it to this same `PATCH` (or a separate verify flow) then; today `email` in the body is 422.

## `POST /me/password`

```json
{"current_password": "…", "new_password": "…"}
```

`new_password` follows the registration rules (8–128 characters) and must differ from the current one.

On success: 200 with a new access and refresh token, the same shape as `/auth/login`. **Replace both stored tokens.** Every other token of this user (other devices and tabs), refresh tokens included, stops working at once:

```json
{"access_token": "eyJ…", "token_type": "bearer", "expires_in": 1800, "refresh_token": "…", "refresh_expires_in": 1209600}
```

Errors (`detail`):
- 403 `{"code": "wrong_password", "message": "Wrong password"}`.
- 422 `{"code": "same_password", "message": "…"}`, or the validation list for a new password under 8 or over 128 characters.
- 429 `{"code": "rate_limited", "message": "…"}` with `Retry-After` (seconds): too many wrong passwords. It shares the login limiter (the same IP and email keys), so wrong passwords here, at login and at delete-my-data count together.

The audit log gets `account.password_changed` (no values).

## How older tokens are revoked

Each token carries a `pwc` claim: when the user's password last changed (`users.password_changed_at`, in microseconds), absent if it never changed. `get_current_user` reads the user on every request anyway and refuses a token whose `pwc` isn't the current one. So a password change, or a reset with an emailed link (SCRUM-562), ends every older token in every worker and after a restart, with nothing kept in memory. The same transaction revokes all the user's [refresh tokens](auth.md#refresh-tokens-scrum-567). `/auth/logout` still revokes one token through the in-memory list (SCRUM-569); a password change also adds the current token to that list.

## Data deletion

Delete-my-data deletes the user's refresh tokens and clears `phone` with the rest of the user row. `password_changed_at` stays: it is a date, not personal data. Restoring a backup doesn't undo a deletion ([backups.md](backups.md#deletions)).
