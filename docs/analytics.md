# Usage counts

How many people ask, sign up, send a request, get a lawyer and book a meeting, for the business model (SCRUM-603). The numbers come from two read-only queries in [backend/scripts/analytics.sql](../backend/scripts/analytics.sql), over rows the app already keeps. Nothing extra is recorded about anyone: no analytics table, no cookies, no outside service.

**Don't publish or share the daily numbers.** On a day with one sign-up or one acceptance, the date alone can point to a person. Share totals for a month or more, and leave out any count below 10.

## What is counted

A day is a day in Cairo, summer time included. Each thing counts once, on the day it happened.

| `event` | `who` | Counts | Does not count |
|---|---|---|---|
| `question_answered` | `guest` | A guest's question that kept its credit: it was answered, or the answer was "no reliable source" | A question that was given back: a failure, a clarification question, an invalid question, or a stream cut off before any part of the answer was sent. The same question sent again with its `Idempotency-Key`. A question refused before it was charged (no credits, rate limit, budget) |
| `question_answered` | `account` | The same, for a signed-in client | The same |
| `credits_used` | `guest`, `account` | The credits those questions cost | The same |
| `sign_up` | `client`, `lawyer` | An account that was created. The email may not be verified yet, and a lawyer may not be approved yet | A sign-up that failed. Admins and the system user |
| `lawyer_request` | `client` | A request sent to a lawyer. Sending the same intake to another lawyer after a decline is a new request | A refused or failed send. What happens to it later (declined, expired, cancelled) changes nothing |
| `acceptance` | `lawyer` | A request a lawyer accepted | A refused or failed accept |
| `booking` | `client` | A meeting that was booked ([meetings.md](meetings.md)). After a cancellation, a new booking counts again | A refused or failed booking, or the same one sent twice. A later cancellation changes nothing |

- **Credits used and questions answered are the same number today,** because a question costs one credit. They are counted separately, so both stay right if a question ever costs more.
- **A cut-off stream** counts once the app has handed over the first part of the answer, exactly when the credit is kept ([credits.md](credits.md)).
- **A question still being answered** counts until it is given back, so today's number can still go down a little. Use days that are over.
- **Demo accounts** (every `.test` address, from `scripts.seed`) are left out. Nobody can sign up with such an address. Demo and real accounts can't send each other requests (SCRUM-443). In rows from before that, a demo client's request to a real lawyer counts nowhere, and a real client's request to a demo lawyer counts as sent (and booked), not as accepted. **Test accounts made with a normal email address count like real ones:** the code cannot tell them apart.

## Run the queries

Both dates are included. `tawkeel` is the `POSTGRES_DB` of your `.env`:

```bash
docker compose exec -T db psql -X -U analytics_reader -d tawkeel -v from_date=2027-01-01 -v to_date=2027-01-31 < backend/scripts/analytics.sql
```

The first result has one row per day, event and `who`; a day without an event has no row. The second is the funnel for the whole period, with zeros. Example with made-up data:

```text
    day     |       event       |   who   | count
------------+-------------------+---------+-------
 2026-11-01 | acceptance        | lawyer  |    13
 2026-11-01 | booking           | client  |     9
 2026-11-01 | credits_used      | account |   320
 2026-11-01 | credits_used      | guest   |   123
 2026-11-01 | lawyer_request    | client  |    24
 2026-11-01 | question_answered | account |   320
 2026-11-01 | question_answered | guest   |   123
 2026-11-01 | sign_up           | client  |    13
 2026-11-01 | sign_up           | lawyer  |     1

 step |       event       |   who   | count
------+-------------------+---------+-------
    1 | question_answered | guest   |  3023
    2 | sign_up           | client  |   389
    3 | question_answered | account |  8977
    4 | lawyer_request    | client  |   653
    5 | acceptance        | lawyer  |   415
    6 | booking           | client  |   301
```

On a made-up year (223,000 ledger rows, 263,000 audit events, 5,400 users) each query took 1.0 to 1.7 seconds. They read whole tables, so run them by hand, not from a page.

### The read-only user

Create it once, as the database owner (`docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'`):

```sql
CREATE ROLE analytics_reader LOGIN;
ALTER ROLE analytics_reader SET default_transaction_read_only = on;
ALTER ROLE analytics_reader SET statement_timeout = '60s';
GRANT SELECT (id, email, role, created_at) ON users TO analytics_reader;
GRANT SELECT (id, client_id) ON requests TO analytics_reader;
GRANT SELECT (actor_id, request_id, action, created_at) ON audit_events TO analytics_reader;
GRANT SELECT (id, user_id) ON credit_accounts TO analytics_reader;
GRANT SELECT (account_id, delta, reason, idempotency_key, created_at) ON credit_ledger TO analytics_reader;
```

It can't change anything, and can't read names, phones, passwords, chats, case text or audit details. **It can read email addresses,** which is how demo accounts are found, and see which account did what. So it is still access to personal data: give it only to people who may see that.

Inside the `db` container no password is asked. To connect from anywhere else, set one first with `\password analytics_reader`.

**After a restore, create this user again.** A backup holds the database, not its users or their rights ([backups.md](backups.md)).

## What the numbers cannot show

- **They don't follow a person.** 100 guest questions and 20 sign-ups do not mean that 20 of those guests signed up. A guest can ask several questions, and the steps can fall in different periods. Compare the steps only as totals.
- **They count actions, not people.** There is no number of visitors, or of guests who only looked.
- **They depend on the ledger and the audit log.** Guest cleanup and delete-my-data keep those rows without the link to the person, so the counts stay the same, also after a restore. If old `credit_ledger` or `audit_events` rows are ever deleted, their counts go with them.
- **A demo account that deletes itself starts to count,** because its address is gone. The same goes for a demo account whose address is changed.

## Changing the queries

- **The definitions are in the file twice,** once per query. Change both; a test compares them.
- **Renaming** `request.created`, `request.accepted`, `meeting.booked`, a ledger reason or the ledger keys fails `tests/test_analytics_integration.py`. Without that, a count would silently drop to zero. Old rows keep the old name, so the queries then need both.
- **Don't count `meetings` rows for bookings.** Delete-my-data deletes them. The audit event `meeting.booked` stays.
- **Browser events (SCRUM-604):** the backend has no endpoint and no table for them. Agree on what is needed before starting, for example which events, and why these counts are not enough.

**Move to a table of hourly counts** (an hour, an event, `who`, a number, filled by a scheduled script from these queries) when one of these is true: ledger or audit rows will be deleted after some time, someone needs the numbers without access to the real tables, or the queries become too slow.

Don't store one row per event instead. PostgreSQL keeps a hidden transaction number (`xmin`) on every row, so even with the time rounded to the hour, each event could be matched to the user or request written at the same moment.
