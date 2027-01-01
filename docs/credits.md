# Credits: free question quota and ledger (SCRUM-542)

Story SCRUM-490. Counter and log-in prompt: SCRUM-543. Tamper tests: SCRUM-682.

## Rules

- **What costs a credit:** one legal-chat question (`POST /client/chat`, `/guest/chat` or their `/stream`) that gets an answer. A saved (cached) answer and "no reliable source" are answers and cost 1. Intake turns are free.
- **Given back** (a `refund` row, +1) when the question gets no answer: a model, retrieval or budget failure or a timeout (even after some sentences were shown; the failure reply replaces them), an invalid question, an error while streaming, or the client disconnecting before any part of the answer was sent (before the first `claim` event, or before the response started). If the client leaves after a `claim`, the server still finishes the answer and saves it in the conversation with its citations, right after its own question even if the client asked again meanwhile, so reloading shows it in order, and the question stays charged; it is given back only if that answer failed. A **clarification** question from the assistant is also given back: the client's follow-up is the charged question, so one answered question costs 1.
- **Not settled** (the server stopped during the answer, or the refund failed): the charge stays in `credit_accounts.open_charges` and is given back at the account's first use after 15 minutes: a resend with the same `Idempotency-Key`, any other question, or an admin grant. `GET /credits` counts it from then on. It is given back once; an answer that still arrives after that is charged again. Until then a resend gets 409, because the answer may still be on its way.
- **Accounts (clients):** at the first question of each Cairo calendar month the balance is brought **up to** `CREDITS_ACCOUNT_MONTHLY` (default 30). It resets and does not accumulate. It never lowers a higher balance, such as one after an admin grant.
- **Guest sessions:** `CREDITS_GUEST_GRANT` (default 3), granted once per guest session. Out of credits → log in.
- **Admins and lawyers** are unlimited; nothing is written for them. Today neither can reach the chat: `/client/*` is clients only, and lawyers have no AI route (the admin `/llm/*` routes are not charged).
- **Every change is in `credit_ledger`**, which is append-only: a database trigger refuses `UPDATE` and `DELETE`, except delete-my-data clearing an admin's note. The balance changes only with the account row locked (`SELECT … FOR UPDATE`), in the same transaction as its ledger row, and a CHECK keeps it ≥ 0. Parallel requests are serialized per subject, so a client-side counter changes nothing.

## Chat (Noura, SCRUM-543)

Send an `Idempotency-Key: <uuid>` header with every question: a **new** UUID per question, and the **same** one only when resending a request whose response never arrived. Without it the server makes one, and a resent request is charged again. The API allows the header from the frontend's origins (CORS). A question that was given back (a failure) can be retried with the same key: the retry is charged as a new attempt (ledger keys `question:<key>`, `question:<key>#2`, …), not refused.

`POST /client/chat` → the reply as before, plus:

```json
{"conversation_id": "…", "reply": {"kind": "answered", "…": "…"}, "credits_remaining": 29}
```

`credits_remaining` already counts a refund (a failed answer shows the same number as before the question). It is `null` when unlimited.

`POST /client/chat/stream`: the `started` event carries `credits_remaining` after the charge, and the final `reply` event carries it again after any refund (use the last one):

```json
{"type": "started", "conversation_id": "…", "credits_remaining": 29}
{"type": "reply", "reply": {"kind": "answer_failed", "…": "…"}, "credits_remaining": 30}
```

The stream refuses **before** it starts, as plain JSON with a status code, never mid-stream.

Errors (`detail`). The check order is: sign-in, consent, AI rate limit (429), budget (503/429), then credits:

| Status | `detail` |
|---|---|
| 402 | `{"code": "credits_exhausted", "message_ar": "…", "retryable": false, "login_required": false, "resets_at": "2026-12-31T22:00:00Z"}` for an account (show `resets_at` as the renewal date) |
| 402 | the same with `"login_required": true, "resets_at": null` for a guest (show the log-in prompt) |
| 409 | `{"code": "duplicate_request", "message_ar": "…", "retryable": false}`: this `Idempotency-Key` was already charged and not given back (answered, or still being answered). Reload the conversation; if there is no reply, the server stopped during the answer: 15 minutes after the question the credit is back and the same key works again |
| 422 | `{"code": "invalid_idempotency_key", "message_ar": "…", "retryable": false}`: the header isn't a UUID |

**In the chat screen** (`frontend/src/lib/chat/credits.ts`, `use-credits.ts`, `components/chat/credits-exhausted.tsx`):

- The counter sits above the message box. Clients see it when the chat opens (`GET /credits`), guests after their first question. Unlimited accounts have none. Clients' balance is read again each time they return to the tab. The chat starts again when another account signs in from another tab.
- When a question ends without a `reply` event, the screen works out the refund itself with the server's rule: an `error` event gives it back, a stop or lost connection only before the first `claim`. If the stream just ends, or after a 409, clients' balance is read again.
- At zero, once the last answer is finished, guests get log-in and sign-up buttons instead of the message box. Clients get the renewal date (Cairo time). Both also get a "retry" that opens the box again, because a question may have been given back since; if there is really nothing left, the server answers 402 and the card returns.
- "Retry" resends the same key. After a 409 it sends a new one, and the message says it counts as a new question: no endpoint returns a conversation's messages, so the screen can't reload the first answer.

### `GET /credits` (any role, consent required)

```json
{"balance": 29, "monthly_allowance": 30, "resets_at": "2026-12-31T22:00:00Z", "unlimited": false}
```

Admins and lawyers: `{"balance": null, "monthly_allowance": null, "resets_at": null, "unlimited": true}`. It writes nothing: before the month's first question it already shows the topped-up balance.

### `GET /credits/ledger?limit=20&before=<id>` (own rows only, newest first)

`limit` 1–100. `before` is the previous page's `next_before`; any other id is 422.

```json
{
  "items": [
    {"id": "…", "delta": -1, "reason": "question", "balance_after": 29,
     "ref_type": "conversation", "ref_id": "…", "note": null, "created_at": "…Z"}
  ],
  "next_before": "…"
}
```

`reason` is one of `monthly_grant`, `guest_grant`, `question`, `refund`, `admin_grant`. `note` is the admin's note on an `admin_grant`, shown to the user. A question's `ref_id` is the conversation it continued (`null` for a new conversation); a refund's is the conversation it was asked in.

## Admin

`POST /admin/credits/grant` with `{"user_id": "…", "amount": 5, "note": "تعويض عن عطل"}` and an optional `Idempotency-Key`. `amount` is 1–1000; `note` is optional, one line, ≤ 500 characters.

→ `{"user_id": "…", "granted": 5, "balance": 35}`. This month's top-up is applied first, so the grant is on top of it. The same key again returns the same result and grants nothing.

Errors: 404 unknown or deleted user; 409 `{"code": "unlimited_role"}` for a lawyer or admin; 422 invalid body. The audit log gets `credits.granted` with `{"user_id", "amount"}`, never the note.

## Guest chat

`POST /guest/chat` and `/guest/chat/stream` charge the guest session exactly as above: the same `Idempotency-Key` header, `credits_remaining`, refunds and errors. The 402 has `"login_required": true` and `"resets_at": null`: show the log-in prompt. `app/guest/quota.py` builds the charge; the subject is the guest session's id, the same one `llm_usage.guest_session_id` stores.

A new guest session is a new subject with a new grant, so the guest abuse limiter (sessions per IP and device) is what bounds that. `GET /credits` needs an account: before the first question a guest screen has no balance to show.

## Notes

- **Data deletion:** `credit_accounts.user_id` is set to null and admins' notes are cleared. The balance and the ledger rows stay, unlinked, for accounting. Deleting a guest session unlinks its account the same way (`services/guest/deletion.py`). A grant and a deletion at the same moment wait for each other: a grant that was first keeps its credits and loses its note, one that comes after gets the 404 of a deleted user.
- **Config:** `CREDITS_ACCOUNT_MONTHLY` (0–10000, default 30), `CREDITS_GUEST_GRANT` (0–100, default 3). See `docs/configuration.md`.
