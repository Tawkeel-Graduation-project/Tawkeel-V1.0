/** SCRUM-550: a request the platform declined is not shown as the lawyer's answer. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { LAWYER_STATUS_HINT } from "@/components/lawyer/request-meta";
import { LAWYER_REQUEST_STATUS_LABELS } from "@/lib/requests/status";

vi.hoisted(() => vi.stubEnv("NEXT_PUBLIC_API_URL", "http://api.test"));
import { getLawyerRequest, listLawyerRequests } from "./api";

const declined = {
  id: "mine",
  niche: "labor",
  status: "declined",
  created_at: "2026-12-01T10:00:00Z",
  responded_at: "2026-12-02T10:00:00Z",
  decline_reason: "القضية خارج نطاق تخصصي.",
  declined_by_system: false,
  case_id: null,
  summary: null,
};
const bySystem = { ...declined, id: "platform", decline_reason: null, declined_by_system: true };

function answer(body: unknown) {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(body), { status: 200 })));
}

afterEach(() => vi.unstubAllGlobals());

describe("a request the platform declined (SCRUM-550)", () => {
  it("is closed by the platform, with no answer date", async () => {
    answer(bySystem);
    const request = await getLawyerRequest("platform", "t");
    expect(request.status).toBe("closed");
    expect(request.respondedAt).toBeNull();
    expect(LAWYER_REQUEST_STATUS_LABELS[request.status]).toBe("مغلق");
    expect(LAWYER_STATUS_HINT[request.status]).toBe("أغلقت المنصة هذا الطلب.");
  });

  it("keeps the lawyer's own decline as it was", async () => {
    answer(declined);
    const request = await getLawyerRequest("mine", "t");
    expect(request.status).toBe("declined");
    expect(request.respondedAt).toBe(declined.responded_at);
    expect(LAWYER_STATUS_HINT[request.status]).toBe("اعتذرت عن هذا الطلب.");
  });

  it("is listed under all requests as closed", async () => {
    answer([declined, bySystem]);
    expect((await listLawyerRequests("t")).map((r) => [r.id, r.status])).toEqual([
      ["mine", "declined"],
      ["platform", "closed"],
    ]);
  });

  it("is left out of the declined tab by the server, which gets the filter", async () => {
    answer([declined]);
    expect((await listLawyerRequests("t", "declined")).map((r) => r.id)).toEqual(["mine"]);
    expect(vi.mocked(fetch).mock.calls[0][0]).toBe("http://api.test/lawyer/requests?status=declined");
  });
});
