# Lawyer verification and the admin review queue (SCRUM-548)

Story SCRUM-494. Screens: SCRUM-546 (lawyer upload) and SCRUM-549 (admin review). Security review: SCRUM-683. When images are deleted after a decision: SCRUM-556.

## Flow

```
not_submitted / rejected --upload 4 images, submit--> pending --approve--> approved (verified)
                                                       pending --reject---> rejected (reason shown)
```

`verified` is still the one flag matching and the client lists read; the database keeps it true exactly when the status is `approved`. Images are stored encrypted (AES-256-GCM) outside the web root. Only admins can open them, and every view is written to the audit log. The lawyer can upload and replace images only while `not_submitted` or `rejected`, and can never download them.

Images are deleted at approval and by `/unverify` (unchanged, through `set_verified`), not at rejection, so a rejected lawyer can replace just the bad image. SCRUM-556 decides the final timing.

## Lawyer (role lawyer, consent required, own profile only)

| Call | Response |
|---|---|
| `GET /lawyer/verification` | `VerificationState` |
| `PUT /lawyer/verification/documents/{kind}` | `VerificationState`. The body is the file itself with its `Content-Type` (`image/jpeg`, `image/png` or `application/pdf`), at most 5 MiB. Not multipart. Replaces an earlier file of that kind. |
| `POST /lawyer/verification/submit` | `VerificationState`, now `pending` |

`kind`: `bar_card`, `id_front`, `id_back`, `selfie`.

```json
{
  "status": "rejected",
  "submitted_at": "2026-12-18T09:00:00.000000Z",
  "decided_at": "2026-12-18T11:30:00.000000Z",
  "rejection_reason_code": "unreadable_document",
  "rejection_note": "صورة البطاقة غير واضحة",
  "documents": {"bar_card": true, "id_front": true, "id_back": true, "selfie": true}
}
```

### Uploads are the raw request body, not multipart

Send the file itself as the body of the `PUT`, with the file's own `Content-Type`. Don't wrap it in `FormData`: a `multipart/form-data` request is refused with 415. There is no form field name. The server reads at most 5 MiB and stops reading a bigger body.

```ts
async function uploadVerificationDocument(
  kind: "bar_card" | "id_front" | "id_back" | "selfie",
  file: File, // from <input type="file" accept="image/jpeg,image/png,application/pdf">
  token: string,
) {
  const res = await fetch(`${API}/lawyer/verification/documents/${kind}`, {
    method: "PUT",
    headers: { Authorization: `Bearer ${token}`, "Content-Type": file.type },
    body: file, // the File itself: no FormData
  });
  if (!res.ok) throw await res.json(); // {detail: {code, message_ar?}}
  return res.json(); // VerificationState
}
```

Errors (`detail`):
- 409 `{"code": "verification_locked", "status": "pending"}`: upload or submit while `pending` or `approved`.
- 409 `{"code": "incomplete", "missing": ["id_back", "bar_card_number"]}`: submit before all four images and `full_name`, `niches`, `city`, `bar_card_number` are set. `bar_card_number` is set with `PATCH /lawyer/profile`. `full_name` and `bar_card_number` can't change while `pending` or `approved` (409 from `PATCH /lawyer/profile`, the detail names the field): the admin checked the ID against them. They can change again once rejected or unverified.
- 413 `too_large`, 415 `unsupported_type`, 422 `invalid_document` (empty, not really JPEG/PNG/PDF, or flagged by the malware scan), each with `message_ar`.
- 429 `rate_limited`: more than 20 uploads in 10 minutes.

## Admin (role admin)

| Call | Response |
|---|---|
| `GET /admin/verification/queue?limit=50&offset=0` | `[QueueItem]`, pending only, oldest submission first. `limit` 1–100. |
| `GET /admin/lawyers/{profile_id}/verification-docs/{kind}` | the decrypted image, with its real `Content-Type` and `Cache-Control: no-store`. 404 if the profile or the image doesn't exist. Every view is audited. |
| `POST /admin/lawyers/{profile_id}/verification/approve` | `AdminLawyer` |
| `POST /admin/lawyers/{profile_id}/verification/reject` with `{"reason_code": "…", "note": "…"}` | `AdminLawyer` |

```json
{
  "profile_id": "…",
  "full_name": "أ. منى",
  "email": "mona@example.com",
  "bar_card_number": "BAR-77",
  "city": "طنطا",
  "niches": ["labor"],
  "submitted_at": "2026-12-18T09:00:00.000000Z",
  "documents": {"bar_card": true, "id_front": true, "id_back": true, "selfie": true}
}
```

`AdminLawyer` (also what `GET /admin/lawyers`, `/verify` and `/unverify` return) is the lawyer's profile plus `email`, `created_at`, `verification_status`, `submitted_at`, `decided_at` and `rejection_reason_code`.

Reject reasons: `unreadable_document`, `mismatch_name`, `invalid_bar_card`, `selfie_mismatch`, `other`. `note` is optional, at most 500 characters, and required for `other`. The lawyer sees both.

Errors: 404 unknown profile; 409 `{"code": "not_pending", "status": "approved"}` when the lawyer isn't pending; 403 `{"code": "self_review"}` when the admin owns the profile (this applies to `/verify` and `/unverify` too).

`/verify` and `/unverify` stay for the demo: `/verify` sets `approved` from any status (no documents needed); `/unverify` sets `not_submitted`, so the lawyer uploads and submits again (their images were deleted when they were approved, and an unverify carries no reason to show them).

## Audit log

`verification.submitted` (the lawyer), `verification.approved`, `verification.rejected` (with `reason_code`, never the note), `verification.doc_viewed` (with `kind`, never the image), plus `lawyer.verified` / `lawyer.unverified` from `set_verified`. Each holds `lawyer_profile_id`.

## Data deletion

Deleting a lawyer's data clears the bar card number, the review dates, the reason and the note, resets the status to `not_submitted`, and removes the image files.
