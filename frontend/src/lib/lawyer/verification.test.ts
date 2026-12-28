/** SCRUM-546: how the lawyer's verification upload screen talks to the API. */
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  DOC_KINDS,
  MAX_DOC_BYTES,
  REJECTION_COPY,
  REJECTION_REASONS,
  VerificationApiError,
  canEdit,
  checkFile,
  fromResponse,
  missingForSubmit,
  missingLabels,
  toVerificationError,
  verificationErrorMessage,
  type VerificationResponse,
} from "./verification";

function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

const allOnFile = { bar_card: true, id_front: true, id_back: true, selfie: true };
const noneOnFile = { bar_card: false, id_front: false, id_back: false, selfie: false };

function response(overrides: Partial<VerificationResponse> = {}): VerificationResponse {
  return {
    status: "not_submitted",
    submitted_at: null,
    decided_at: null,
    rejection_reason_code: null,
    rejection_note: null,
    documents: noneOnFile,
    documents_expire_at: null,
    ...overrides,
  };
}

const fullProfile = { fullName: "أ. منى علي", niches: ["labor"], city: "طنطا", barCardNumber: "12345" };

describe("canEdit (SCRUM-548 state rules: uploads only before submitting or after a rejection)", () => {
  it("allows uploads and submit while not submitted or rejected", () => {
    expect(canEdit("not_submitted")).toBe(true);
    expect(canEdit("rejected")).toBe(true);
  });

  it("locks everything while pending or approved", () => {
    expect(canEdit("pending")).toBe(false);
    expect(canEdit("approved")).toBe(false);
  });
});

describe("checkFile (only JPEG, PNG or PDF up to 5 MiB, checked before uploading)", () => {
  it("accepts JPEG, PNG and PDF within the limit", () => {
    for (const type of ["image/jpeg", "image/png", "application/pdf"]) {
      expect(checkFile({ type, size: 1000 })).toBeNull();
    }
    expect(checkFile({ type: "image/jpeg", size: MAX_DOC_BYTES })).toBeNull();
  });

  it("refuses a file over 5 MiB", () => {
    expect(checkFile({ type: "image/png", size: MAX_DOC_BYTES + 1 })).toBe("too_large");
  });

  it("refuses other types, including HEIC and a missing type", () => {
    expect(checkFile({ type: "image/heic", size: 1000 })).toBe("type");
    expect(checkFile({ type: "image/gif", size: 1000 })).toBe("type");
    expect(checkFile({ type: "", size: 1000 })).toBe("type");
  });

  it("refuses an empty file", () => {
    expect(checkFile({ type: "image/jpeg", size: 0 })).toBe("empty");
  });
});

describe("missingForSubmit (what POST /lawyer/verification/submit would refuse)", () => {
  it("nothing is missing with four images and a full profile", () => {
    expect(missingForSubmit(allOnFile, fullProfile)).toEqual([]);
  });

  it("lists missing images first, in the backend's order", () => {
    expect(missingForSubmit({ ...allOnFile, id_back: false, bar_card: false }, fullProfile)).toEqual([
      "bar_card",
      "id_back",
    ]);
  });

  it("needs the name, niches, city and bar card number (blank counts as missing)", () => {
    const empty = { fullName: "  ", niches: [], city: null, barCardNumber: " " };
    expect(missingForSubmit(allOnFile, empty)).toEqual(["full_name", "niches", "city", "bar_card_number"]);
  });
});

describe("missingLabels", () => {
  it("names every document and field in Arabic", () => {
    const labels = missingLabels([...DOC_KINDS, "full_name", "niches", "city", "bar_card_number"]);
    expect(labels).toEqual([
      "كارنيه النقابة",
      "البطاقة الشخصية: الوجه",
      "البطاقة الشخصية: الظهر",
      "صورة شخصية مع البطاقة",
      "الاسم",
      "التخصصات",
      "المدينة",
      "رقم القيد",
    ]);
  });
});

describe("fromResponse (GET /lawyer/verification)", () => {
  it("maps a rejected state with the reason, note and deadline", () => {
    const state = fromResponse(
      response({
        status: "rejected",
        decided_at: "2026-12-18T11:30:00Z",
        rejection_reason_code: "unreadable_document",
        rejection_note: "صورة البطاقة غير واضحة",
        documents: allOnFile,
        documents_expire_at: "2027-01-01T11:30:00Z",
      }),
    );
    expect(state.status).toBe("rejected");
    expect(state.rejectionReason).toBe("unreadable_document");
    expect(state.rejectionNote).toBe("صورة البطاقة غير واضحة");
    expect(state.documentsExpireAt).toBe("2027-01-01T11:30:00Z");
    expect(state.documents).toEqual(allOnFile);
  });

  it("reads an unknown reason code as 'other', and a blank note as none", () => {
    const state = fromResponse(response({ status: "rejected", rejection_reason_code: "new_reason", rejection_note: "  " }));
    expect(state.rejectionReason).toBe("other");
    expect(state.rejectionNote).toBeNull();
  });

  it("has a lawyer-facing explanation for every rejection reason", () => {
    for (const reason of REJECTION_REASONS) expect(REJECTION_COPY[reason]).toBeTruthy();
  });
});

describe("toVerificationError (error statuses map to what the screen shows)", () => {
  it("401: session ended; 404: no lawyer profile", async () => {
    expect((await toVerificationError(json(401, { detail: "x" }))).code).toBe("unauthorized");
    expect((await toVerificationError(json(404, { detail: "Lawyer profile not found" }))).code).toBe("no_profile");
  });

  it("403 consent_required asks for consent", async () => {
    const res = json(403, { detail: { code: "consent_required", missing: ["terms"] } });
    expect((await toVerificationError(res)).code).toBe("consent_required");
  });

  it("409 verification_locked: already pending or approved", async () => {
    const res = json(409, { detail: { code: "verification_locked", status: "pending" } });
    expect((await toVerificationError(res)).code).toBe("locked");
  });

  it("409 incomplete carries the missing list, and the message names it in Arabic", async () => {
    const res = json(409, { detail: { code: "incomplete", missing: ["id_back", "bar_card_number"] } });
    const err = await toVerificationError(res);
    expect(err.code).toBe("incomplete");
    expect(err.missing).toEqual(["id_back", "bar_card_number"]);
    expect(verificationErrorMessage(err)).toContain("البطاقة الشخصية: الظهر، رقم القيد");
  });

  it("413, 415 and 422 invalid_document: the file was refused", async () => {
    expect((await toVerificationError(json(413, { detail: { code: "too_large" } }))).code).toBe("invalid_file");
    expect((await toVerificationError(json(415, { detail: { code: "unsupported_type" } }))).code).toBe("invalid_file");
    expect((await toVerificationError(json(422, { detail: { code: "invalid_document" } }))).code).toBe("invalid_file");
  });

  it("429 rate_limited reads Retry-After into minutes", async () => {
    const err = await toVerificationError(json(429, { detail: { code: "rate_limited" } }, { "Retry-After": "90" }));
    expect(err.code).toBe("rate_limited");
    expect(err.retryAfter).toBe(90);
    expect(verificationErrorMessage(err)).toContain("2 دقائق");
  });

  it("anything else is unknown, and a non-API error gets the generic message", async () => {
    expect((await toVerificationError(json(500, {}))).code).toBe("unknown");
    expect(verificationErrorMessage(new Error("boom"))).toBe(verificationErrorMessage(new VerificationApiError("unknown")));
  });
});

describe("uploadVerificationDocument (the file is the raw body, never multipart)", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    vi.resetModules();
  });

  it("PUTs the file itself with its own Content-Type and the bearer token", async () => {
    vi.stubEnv("NEXT_PUBLIC_API_URL", "https://api.example.test/");
    const fetchMock = vi.fn(async () => json(200, response({ documents: { ...noneOnFile, selfie: true } })));
    vi.stubGlobal("fetch", fetchMock);
    vi.resetModules();
    const { uploadVerificationDocument } = await import("./verification");

    const file = new File([new Uint8Array([0xff, 0xd8, 0xff])], "selfie.jpg", { type: "image/jpeg" });
    const state = await uploadVerificationDocument("tok", "selfie", file);

    expect(state.documents.selfie).toBe(true);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("https://api.example.test/lawyer/verification/documents/selfie");
    expect(init.method).toBe("PUT");
    expect(init.cache).toBe("no-store");
    expect(init.body).toBe(file);
    expect(init.body).not.toBeInstanceOf(FormData);
    expect(init.headers).toEqual({ "Content-Type": "image/jpeg", Authorization: "Bearer tok" });
  });
});

describe("practice mode (no API): the same rules as the server", () => {
  afterEach(() => vi.resetModules());

  it("refuses submit until all four images and the profile fields are there, then locks", async () => {
    vi.resetModules();
    const v = await import("./verification");
    const profile = await import("./profile");

    const incomplete = await v.submitVerification(null).catch((e: unknown) => e);
    expect(incomplete).toBeInstanceOf(v.VerificationApiError);
    expect((incomplete as InstanceType<typeof v.VerificationApiError>).missing).toContain("bar_card");

    const img = new File([new Uint8Array([1])], "x.png", { type: "image/png" });
    for (const kind of v.DOC_KINDS) await v.uploadVerificationDocument(null, kind, img);
    await profile.updateLawyerProfile(null, { city: "طنطا", barCardNumber: "12345" });

    const sent = await v.submitVerification(null);
    expect(sent.status).toBe("pending");

    const locked = await v.uploadVerificationDocument(null, "selfie", img).catch((e: unknown) => e);
    expect((locked as InstanceType<typeof v.VerificationApiError>).code).toBe("locked");
  });
});
