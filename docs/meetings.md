# Meetings: booking and cancelling (SCRUM-381, SCRUM-506)

The client books a time with the lawyer who accepted their request. The lawyer does not approve it. Either side can cancel. This is the server side: the screens are SCRUM-383 (booking) and SCRUM-506 (cancelling), and the list of times is SCRUM-380.

## Rules

- **A meeting takes 30 minutes** and starts on the hour or half hour, with no gap between meetings.
- **It is booked from 4 hours to 14 days ahead,** inside the lawyer's weekly hours, outside their time off, and not at the same time as another meeting of the lawyer or the client.
- **One meeting per request.** After a cancellation the client can book again, up to 5 bookings per request in 24 hours. Cancelled bookings count, so booking and cancelling can't be repeated to flood the lawyer. After a meeting has taken place, the request can't have another one.
- **The request must be accepted and its case open.** A lawyer who is no longer verified gets no new bookings. The meetings they have stay.
- **Either side cancels until the start time,** and no reason is asked. The time is free at once.
- **Time off over a booked meeting is refused.** The lawyer cancels the meeting first. New weekly hours leave booked meetings alone.
- **A meeting is over** when `ends_at` has passed and it was not cancelled. There is no status for it.
- **Deleted accounts:** a client's meetings are deleted, and the lawyer hears the time of a coming one and nothing about the client. A lawyer's coming meetings are cancelled, and the clients are told.

Weekly hours are Cairo clock times. When the clocks go forward, times that do not exist that night are not offered; when they go back, the repeated hour is offered once. Everything stored and returned is UTC.

## API

| Call | Success |
|---|---|
| `POST /client/requests/{request_id}/meeting` with `{"starts_at": "2027-01-11T08:00:00Z"}` | 201 and the meeting. The same time again: 200 and the same meeting |
| `POST /client/meetings/{meeting_id}/cancel`, no body | 200 and the meeting. Cancelled already: 200, nothing changes |
| `POST /lawyer/meetings/{meeting_id}/cancel`, no body | The same |

```json
{
  "id": "0b1e…",
  "request_id": "a41d…",
  "starts_at": "2027-01-11T08:00:00Z",
  "ends_at": "2027-01-11T08:30:00Z",
  "status": "booked"
}
```

`status` is `booked` or `cancelled`. `starts_at` needs an offset or `Z`; the server sets the end. The same object is in `meeting` on every request in `GET /client/requests` and `GET /lawyer/requests` (and on one request): the booked meeting, or else the last cancelled one, or `null`.

### Errors

| Status | `detail.code` | When | What to do |
|---|---|---|---|
| 401 | | Not signed in, or the account was deleted | Sign in |
| 403 | | Not your request or meeting | |
| 404 | | Unknown request or meeting, or the client just deleted their data | |
| 409 | `slot_taken` | Another client has this time | Load the times again |
| 409 | `slot_unavailable` | The lawyer is not free then, or it is too soon or too far ahead | Load the times again |
| 409 | `client_busy` | The client has another meeting then | Pick another time |
| 409 | `meeting_exists` | This request has a meeting at another time, or had one already | Cancel it first, if it has not started |
| 409 | `request_not_accepted` | The lawyer has not accepted the request | |
| 409 | `case_closed` | The case is closed | |
| 409 | `lawyer_unavailable` | The lawyer is no longer verified, or deleted their account | |
| 409 | `meeting_started` | Cancelling: it has started | |
| 422 | | No offset, not on the hour or half hour, or another field | |
| 429 | `booking_limit` | 5 bookings on this request in 24 hours | Wait `retry_after_seconds` (also in `Retry-After`) |

Every 409 and 429 above has `{"detail": {"code", "message_ar", "retryable": false}}`, and `message_ar` can be shown as it is. `POST /lawyer/availability/blocks` answers 409 `block_overlaps_meetings` in the same shape.

## For the list of times (SCRUM-380)

`services.meetings.service.open_slots_for(db, request, now=...)` returns the times this client can book with this lawyer, soonest first, as `OpenSlot(starts_at, ends_at)` in UTC. Booking checks with the same function, so the list and the check can't disagree. It reserves nothing: a time can be taken before the client picks it, so `slot_taken` can always happen. Rank or filter its result; don't build a second list. Post back only `starts_at`.

## Two things at once

Booking, cancelling, time off, weekly hours, unverifying and account deletion lock in the order of [request-expiry.md](request-expiry.md): the lawyer's profile, the client's user row, then the request. So bookings of one lawyer or one client run one after the other, and nothing ends in a deadlock. The database also refuses, by itself, two booked meetings at the same time for one lawyer or one client, and a second booked meeting on a request.

The audit event (`meeting.booked`, `meeting.cancelled`), the [notification](notifications.md) and the meeting are saved together or not at all.

## Deployment

Two migrations: `e4a7c1d95b38` (meetings) and `f6b1d8a3c247` (notification types). There is no new setting. **Check both points below on the hosted database before deploying.** If one of them is wrong, the migration stops with a message and changes nothing.

### 1. The `btree_gist` extension

It comes with PostgreSQL, but a hosted database can refuse it. Run this as the user that runs the migrations; it changes nothing:

```sql
BEGIN;
CREATE EXTENSION IF NOT EXISTS btree_gist;
ROLLBACK;
```

- **No error:** the migration can install it.
- **`permission denied`:** the user needs `CREATE` on the database, or the owner runs `CREATE EXTENSION btree_gist;` once.
- **`not available` or `not allow-listed`:** turn it on in the provider's settings, or ask them.

### 2. Old meetings that break the rules

No released version could book a meeting, so the table should be empty: `SELECT count(*) FROM meetings;`. If it is not, the migration keeps every row. It stops when it finds one of these, and lists every id with its problem:

- a status that is not `booked` or `cancelled`
- a booked meeting that does not end after it starts
- booked meetings of one lawyer or one client that overlap
- two booked meetings on one request

A person then decides which meeting is real, and cancels the others: `UPDATE meetings SET status = 'cancelled' WHERE id = '…';`. Nothing has to be deleted. Then upgrade again. A kept old meeting gets the date of its request as its booking date.

### Going back

`alembic downgrade b8e2c5f9a417` keeps every meeting, but forgets when each was booked. It deletes the notifications about meetings, because the older version can't show them. The extension stays.

## Not built

- **Screens** and the endpoint that lists the times (SCRUM-380, SCRUM-383, SCRUM-506).
- **Reminders, a place or a link, moving a meeting** (cancel and book again).
- **The next free time in the lawyer suggestions** does not look at booked meetings yet.
- **Closing a case.** Nothing in the product closes a case yet; `case_closed` only covers a status changed by hand. The code that adds closing must cancel the coming meeting in the same transaction and tell the client, with the locks above.
