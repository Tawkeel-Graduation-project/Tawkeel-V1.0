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

## The bell (SCRUM-572)

`frontend/src/components/notifications/notification-bell.tsx`, in the top bar for clients and lawyers (no type is sent to admins). It polls `unread-count` every 15 seconds while the tab is visible and never more often, waits for `Retry-After` on a 429, and stops on a 401. Opening it loads the list, and new ones are added while it is open; clicking a notification marks it read and opens its `link` (if that page is already open, it reads its data again: `useOpenedHere`). A `link` that is not a path inside the app opens the role's home page instead.

## Types

| Type | Sent to | Target | Shows the other party's name |
|---|---|---|---|
| `request_received` | lawyer | request | only once accepted (never, in practice) |
| `request_accepted` | client | request | the lawyer's |
| `request_declined` | client | request | the lawyer's |
| `request_expired` | client, lawyer | request | the lawyer's to the client; the client's to the lawyer only once accepted |
| `request_cancelled` | lawyer | request | only once accepted |
| `request_lawyer_unavailable` | client | request | no (the platform declined it: the lawyer was unverified or deleted their data; no reason, no blame) |
| `verification_approved` | lawyer | verification (their profile) | no |
| `verification_rejected` | lawyer | verification (their profile) | no; one short line per reason code (`params.reason_code`), never the admin's note |

Names are looked up when the notification is read, so the rule follows the request's current status, and once a user deletes their data (SCRUM-560) their name disappears from everyone's notifications, which fall back to the wording without a name. Target types: `request`, `case`, `intake`, `verification`, `profile`.

## Links

| Target | Client | Lawyer |
|---|---|---|
| request | `/client/requests/{intake_id}` (`/client/requests` for old requests with no intake) | `/lawyer/requests/{request_id}` |
| case | `/client` | `/lawyer/cases/{case_id}` |
| intake | `/client/requests/{intake_id}` | `/lawyer` |
| verification | – | `/lawyer/verification` |
| profile | `/client/profile` | `/lawyer/profile` |

Links are not stored: they are built each time a notification is read, so older notifications follow this table too.

## Writing notifications (backend)

`services.notifications.service.notify(db, user_id, type, target_type, target_id, params=None)` adds one row to the caller's transaction (no commit), so it is saved only with the event. It refuses (`NotificationError`) an unknown type, a type not sent to the receiver's role, the wrong target type, a target that isn't the receiver's, and params that aren't ids or short codes. It writes nothing for a deleted receiver. No text is stored, and free text from users never goes in; `messages_for(db, notifications, role)` renders a page of them.

## What emits them (SCRUM-571)

Every notification is written in the **same transaction** as the change it reports: a rollback writes nothing, and a repeated no-op (a second unverify, a replayed approve) writes nothing new. The person who acted is never notified.

| Event | Where | Receiver | Type | Link |
|---|---|---|---|---|
| Request sent (`POST /client/intakes/{id}/send`, also a re-send) | `services.requests.send.send_request` | lawyer | `request_received` | `/lawyer/requests/{request_id}` |
| Lawyer accepts | `transition_request` → accepted | client | `request_accepted` | `/client/requests/{intake_id}` |
| Lawyer declines | `transition_request` → declined | client | `request_declined` | `/client/requests/{intake_id}` |
| Platform declines (lawyer unverified, or the lawyer deleted their data) | `decline_sent_requests` → `transition_request(by_system=True)` | client | `request_lawyer_unavailable` | `/client/requests/{intake_id}` |
| Request expires (`scripts.expire_requests`, SCRUM-575) | `transition_request` → expired | client and lawyer | `request_expired` | as above, per role |
| Client cancels (`POST /client/requests/{id}/cancel`, SCRUM-575) | `transition_request` → cancelled | lawyer | `request_cancelled` | `/lawyer/requests/{request_id}` |
| Verification approved (queue approve or `/verify`) | `services.lawyers.profile.set_verified` | lawyer | `verification_approved` | `/lawyer/verification` |
| Verification rejected | `services.lawyers.verification.reject` | lawyer | `verification_rejected` | `/lawyer/verification` |

Every status change of a request goes through `services.requests.service.transition_request`, so the cancel and expiry flows notify without code of their own. Unverifying a lawyer sends the lawyer nothing (only their clients hear, through `request_lawyer_unavailable`).

**Booking (SCRUM-381, not built):** no booking code exists, so nothing is emitted. When it lands, add its types to `NotificationType` (the marked place in `services/notifications/types.py`), their templates and targets, a migration for the type CHECK, and call `notify` in the same transaction as each booking change, for the other party only.
