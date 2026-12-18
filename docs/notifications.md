# In-app notifications (SCRUM-570)

Story SCRUM-502. Events are written by SCRUM-571; the bell and list UI is SCRUM-572.

## API

All routes need a signed-in user (any role) and the current terms and privacy consents. Users only ever see and mark their own notifications.

| Call | Response |
|---|---|
| `GET /notifications?unread_only=false&limit=20&before=<id>` | `{"items": [Notification], "next_before": "<id>" \| null}`, newest first. `limit` 1–50. For the next page pass `next_before` as `before`. An unknown `before` is 400. |
| `GET /notifications/unread-count` | `{"unread": 3}` |
| `POST /notifications/{id}/read` | the `Notification`, now `is_read: true`. Idempotent. Someone else's or a missing id is 404. |
| `POST /notifications/read-all` | `{"updated": 2}` |

```json
{
  "id": "6f1c…",
  "type": "request_accepted",
  "message": "تم قبول طلبك من أ. محمود.",
  "link": "/client/requests/2b9e…",
  "target_type": "request",
  "target_id": "a41d…",
  "is_read": false,
  "created_at": "2026-12-18T09:15:02.123456Z"
}
```

`message` is rendered by the server from a fixed Arabic template **each time it is read**, using the names as they are now; nothing but the type, the target and ids is stored. Show it as text. `link` is the page for the signed-in user's role.

## Polling and limits

"Within seconds" means polling: call `unread-count` every **15 seconds** while the app is open, and load the list when the bell is opened. Limits per user, per minute: **20** `unread-count` calls; **60** calls to the list, `read` and `read-all` together. Over the limit: 429 with `Retry-After` and `{"detail": {"code": "rate_limited", "message_ar": "…", "retryable": true}}`. The limits are in memory, per server process.

## Types

| Type | Sent to | Target | Shows the other party's name |
|---|---|---|---|
| `request_received` | lawyer | request | only once accepted (never, in practice) |
| `request_accepted` | client | request | the lawyer's |
| `request_declined` | client | request | the lawyer's |
| `request_expired` | client, lawyer | request | the lawyer's to the client; the client's to the lawyer only once accepted |
| `request_cancelled` | lawyer | request | only once accepted |
| `verification_approved` | lawyer | verification (their profile) | no |
| `verification_rejected` | lawyer | verification (their profile) | no |

Names are looked up when the notification is read, so the rule follows the request's current status, and once a user deletes their data (SCRUM-560) their name disappears from everyone's notifications, which fall back to the wording without a name. Target types: `request`, `case`, `intake`, `verification`, `profile`.

## Links

| Target | Client | Lawyer |
|---|---|---|
| request | `/client/requests/{intake_id}` (`/client/requests` for old requests with no intake) | `/lawyer/requests/{request_id}` |
| case | `/client` | `/lawyer/cases/{case_id}` |
| intake | `/client/requests/{intake_id}` | `/lawyer` |
| verification, profile | `/client/profile` | `/lawyer/profile` |

## Writing notifications (backend)

`services.notifications.service.notify(db, user_id, type, target_type, target_id, params=None)` adds one row to the caller's transaction (no commit), so it is saved only with the event. It refuses (`NotificationError`) an unknown type, a type not sent to the receiver's role, the wrong target type, a target that isn't the receiver's, and params that aren't ids or short codes. It writes nothing for a deleted receiver. No text is stored, and free text from users never goes in; `messages_for(db, notifications, role)` renders a page of them.
