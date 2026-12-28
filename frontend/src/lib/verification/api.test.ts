/**
 * SCRUM-549 admin review screen: the verification client maps the queue,
 * sends the token, loads a document only on request, sends the reject reason
 * and note, refuses a rejection the backend would refuse, and turns the
 * backend's 403 / 409 codes into errors the screen can explain.
 */
import { afterEach, describe, expect, it, vi } from "vitest";

const ITEM = {
  profile_id: "4f9c2f7e-0000-4000-8000-000000000001",
  full_name: "أحمد علي",
  email: "lawyer@example.com",
  bar_card_number: "12345",
  city: "القاهرة",
  niches: ["labor"],
  submitted_at: "2026-12-20T10:00:00Z",
  documents: { bar_card: true, id_front: true, id_back: false, selfie: true },
};
const ID = ITEM.profile_id;

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

async function load(apiUrl: string | undefined) {
  vi.resetModules();
  vi.stubEnv("NEXT_PUBLIC_API_URL", apiUrl ?? "");
  return import("./api");
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("listVerificationQueue", () => {
  it("SCRUM-549: maps the queue and sends the admin's token", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json(200, [ITEM]));
    vi.stubGlobal("fetch", fetchMock);
    const { listVerificationQueue } = await load("http://api.test/");
    await expect(listVerificationQueue("tok")).resolves.toEqual([
      {
        profileId: ID,
        fullName: "أحمد علي",
        email: "lawyer@example.com",
        barCardNumber: "12345",
        city: "القاهرة",
        niches: ["labor"],
        submittedAt: "2026-12-20T10:00:00Z",
        documents: ITEM.documents,
      },
    ]);
    expect(fetchMock.mock.calls[0][0]).toBe("http://api.test/admin/verification/queue?limit=100&offset=0");
    expect(fetchMock.mock.calls[0][1].headers).toEqual({ Authorization: "Bearer tok" });
  });

  it("SCRUM-549: reads every page, so no pending lawyer is hidden", async () => {
    const { QUEUE_PAGE_SIZE } = await load("http://api.test");
    const full = Array.from({ length: QUEUE_PAGE_SIZE }, (_, i) => ({ ...ITEM, profile_id: `p${i}` }));
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(json(200, full))
      .mockResolvedValueOnce(json(200, [{ ...ITEM, profile_id: "last" }]));
    vi.stubGlobal("fetch", fetchMock);
    const { listVerificationQueue } = await load("http://api.test");
    const items = await listVerificationQueue("tok");
    expect(items).toHaveLength(QUEUE_PAGE_SIZE + 1);
    expect(items.at(-1)?.profileId).toBe("last");
    expect(fetchMock.mock.calls[1][0]).toBe(
      `http://api.test/admin/verification/queue?limit=${QUEUE_PAGE_SIZE}&offset=${QUEUE_PAGE_SIZE}`,
    );
  });

  it("a non-admin gets 'forbidden' (the backend decides the role)", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(403, { detail: "Insufficient permissions" })));
    const { listVerificationQueue } = await load("http://api.test");
    await expect(listVerificationQueue("tok")).rejects.toMatchObject({ code: "forbidden" });
  });

  it("a network failure is a 'network' error", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("offline")));
    const { listVerificationQueue } = await load("http://api.test");
    await expect(listVerificationQueue("tok")).rejects.toMatchObject({ code: "network" });
  });

  it("practice mode (no API) has an empty queue and calls nothing", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const { listVerificationQueue } = await load(undefined);
    await expect(listVerificationQueue(null)).resolves.toEqual([]);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("loadVerificationDocument", () => {
  it("SCRUM-549: fetches one document by profile id and kind, with the token", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(new Blob(["img"], { type: "image/png" })));
    vi.stubGlobal("fetch", fetchMock);
    const { loadVerificationDocument } = await load("http://api.test");
    const blob = await loadVerificationDocument(ID, "id_back", "tok");
    expect(await blob.text()).toBe("img");
    expect(fetchMock.mock.calls[0][0]).toBe(`http://api.test/admin/lawyers/${ID}/verification-docs/id_back`);
    expect(fetchMock.mock.calls[0][1].headers).toEqual({ Authorization: "Bearer tok" });
  });

  it("a missing document is 'not_found'", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(404, { detail: "Verification document not found" })));
    const { loadVerificationDocument } = await load("http://api.test");
    await expect(loadVerificationDocument(ID, "selfie", "tok")).rejects.toMatchObject({ code: "not_found" });
  });
});

describe("approveVerification", () => {
  it("SCRUM-549: posts to the approve endpoint with the token", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json(200, {}));
    vi.stubGlobal("fetch", fetchMock);
    const { approveVerification } = await load("http://api.test");
    await approveVerification(ID, "tok");
    expect(fetchMock.mock.calls[0][0]).toBe(`http://api.test/admin/lawyers/${ID}/verification/approve`);
    expect(fetchMock.mock.calls[0][1].method).toBe("POST");
    expect(fetchMock.mock.calls[0][1].headers).toEqual({ Authorization: "Bearer tok" });
  });

  it("already decided (409 not_pending) is 'not_pending'", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(json(409, { detail: { code: "not_pending", status: "approved" } })),
    );
    const { approveVerification } = await load("http://api.test");
    await expect(approveVerification(ID, "tok")).rejects.toMatchObject({ code: "not_pending" });
  });

  it("an incomplete profile (409, plain detail) is 'incomplete'", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(409, { detail: "Profile is incomplete" })));
    const { approveVerification } = await load("http://api.test");
    await expect(approveVerification(ID, "tok")).rejects.toMatchObject({ code: "incomplete" });
  });

  it("reviewing one's own profile (403 self_review) is 'self_review'", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(403, { detail: { code: "self_review", message: "x" } })));
    const { approveVerification } = await load("http://api.test");
    await expect(approveVerification(ID, "tok")).rejects.toMatchObject({ code: "self_review" });
  });
});

describe("rejectVerification", () => {
  it("SCRUM-549: sends the reason code and the trimmed note", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json(200, {}));
    vi.stubGlobal("fetch", fetchMock);
    const { rejectVerification } = await load("http://api.test");
    await rejectVerification(ID, "unreadable_document", "  الصورة مهزوزة  ", "tok");
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`http://api.test/admin/lawyers/${ID}/verification/reject`);
    expect(init.method).toBe("POST");
    expect(init.headers).toEqual({ "Content-Type": "application/json", Authorization: "Bearer tok" });
    expect(JSON.parse(init.body)).toEqual({ reason_code: "unreadable_document", note: "الصورة مهزوزة" });
  });

  it("an empty note is sent as null", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json(200, {}));
    vi.stubGlobal("fetch", fetchMock);
    const { rejectVerification } = await load("http://api.test");
    await rejectVerification(ID, "mismatch_name", "   ", "tok");
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ reason_code: "mismatch_name", note: null });
  });

  it("'other' without a note is refused before any call (the lawyer must see why)", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const { rejectVerification } = await load("http://api.test");
    await expect(rejectVerification(ID, "other", " ", "tok")).rejects.toMatchObject({ code: "invalid" });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("a note over the limit is refused before any call", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const { rejectVerification, REJECTION_NOTE_MAX } = await load("http://api.test");
    await expect(
      rejectVerification(ID, "other", "x".repeat(REJECTION_NOTE_MAX + 1), "tok"),
    ).rejects.toMatchObject({ code: "invalid" });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("a 422 from the backend is 'invalid'", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(422, { detail: [] })));
    const { rejectVerification } = await load("http://api.test");
    await expect(rejectVerification(ID, "mismatch_name", "", "tok")).rejects.toMatchObject({ code: "invalid" });
  });
});

describe("rejectionProblem", () => {
  it("SCRUM-549: needs a reason; 'other' needs a note; the note has a limit", async () => {
    const { rejectionProblem, REJECTION_NOTE_MAX } = await load("http://api.test");
    expect(rejectionProblem("", "")).not.toBeNull();
    expect(rejectionProblem("other", "  ")).not.toBeNull();
    expect(rejectionProblem("other", "سبب")).toBeNull();
    expect(rejectionProblem("selfie_mismatch", "")).toBeNull();
    expect(rejectionProblem("selfie_mismatch", "x".repeat(REJECTION_NOTE_MAX + 1))).not.toBeNull();
  });
});
