/** SCRUM-615: the intake's reading of backend error bodies stays fixed. */
import { describe, expect, it } from "vitest";
import { serviceDetail } from "./api";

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
