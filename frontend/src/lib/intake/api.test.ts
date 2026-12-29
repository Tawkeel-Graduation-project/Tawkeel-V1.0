/** SCRUM-615: the intake's reading of backend error bodies stays fixed. */
import { describe, expect, it } from "vitest";
import { declinedLawyerIds, fromMatches, serviceDetail, type Intake } from "./api";

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("serviceDetail", () => {
  it("503 budget_exceeded: message and retryable false", async () => {
    const res = json(503, { detail: { code: "budget_exceeded", message_ar: "متوقف مؤقتاً.", retryable: false } });
    expect(await serviceDetail(res)).toEqual({ messageAr: "متوقف مؤقتاً.", retryable: false });
  });

  it("429 user_limit_reached: message and retryable false", async () => {
    const res = json(429, { detail: { code: "user_limit_reached", message_ar: "الحد اليومي.", retryable: false } });
    expect(await serviceDetail(res)).toEqual({ messageAr: "الحد اليومي.", retryable: false });
  });

  it("429 with the structured detail from #31", async () => {
    const res = json(429, { detail: { code: "rate_limited", message_ar: "انتظر دقيقة.", retryable: true } });
    expect(await serviceDetail(res)).toEqual({ messageAr: "انتظر دقيقة.", retryable: true });
  });

  it("429 with a string detail: nothing to show, the caller uses its own text", async () => {
    expect(await serviceDetail(json(429, { detail: "AI rate limit exceeded" }))).toBeNull();
  });

  it("403 consent_required carries no Arabic message", async () => {
    expect(await serviceDetail(json(403, { detail: { code: "consent_required", missing: ["terms"] } }))).toBeNull();
  });

  it("missing or wrong-typed retryable is left undefined", async () => {
    expect(await serviceDetail(json(503, { detail: { message_ar: "خطأ", retryable: "no" } }))).toEqual({
      messageAr: "خطأ",
      retryable: undefined,
    });
  });

  it("a body that isn't JSON, or a blank message: null", async () => {
    expect(await serviceDetail(new Response("oops", { status: 500 }))).toBeNull();
    expect(await serviceDetail(json(500, { detail: { message_ar: " " } }))).toBeNull();
  });

  it("does not use up the body: the caller can still read it", async () => {
    const res = json(503, { detail: { message_ar: "خطأ" } });
    await serviceDetail(res);
    expect(await res.json()).toEqual({ detail: { message_ar: "خطأ" } });
  });
});

/** SCRUM-551: the verified badge follows the server's flag, never assumed. */
describe("fromMatches verified flag", () => {
  const lawyer = {
    id: "l1",
    full_name: "أ. سارة",
    niches: ["labor"],
    city: null,
    fee_min: null,
    fee_max: null,
    years_experience: null,
    bio: null,
    rating: null,
    within_budget: null,
    nearest: false,
    explanation: "",
  };
  const matches = (l: object) => ({ ranking_rule: "", notes: [], lawyers: [l as typeof lawyer] });

  it("SCRUM-551: keeps verified=true from the server", () => {
    expect(fromMatches(matches({ ...lawyer, verified: true })).lawyers[0].verified).toBe(true);
  });

  it("SCRUM-551: false or a missing flag shows no badge", () => {
    expect(fromMatches(matches({ ...lawyer, verified: false })).lawyers[0].verified).toBe(false);
    expect(fromMatches(matches(lawyer)).lawyers[0].verified).toBe(false);
  });
});

describe("declinedLawyerIds", () => {
  it("leaves out platform declines, so a re-verified lawyer can be chosen (SCRUM-550)", () => {
    const declined = (lawyerId: string, declinedBySystem: boolean) => ({
      id: lawyerId,
      lawyerId,
      status: "declined" as const,
      createdAt: "2026-12-01T00:00:00Z",
      respondedAt: null,
      declineReason: null,
      declinedBySystem,
    });
    const intake = { previousRequests: [declined("a", false)], request: declined("b", true) } as unknown as Intake;
    expect(declinedLawyerIds(intake)).toEqual(["a"]);
  });
});
