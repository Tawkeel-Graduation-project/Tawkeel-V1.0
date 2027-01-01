/** SCRUM-543: the remaining-credits counter and what happens at zero. */
import { afterEach, describe, expect, it, vi } from "vitest";
import { ChatApiError, failedFields, failure } from "./api";
import { balanceAfterFailure, creditsLabel, newQuestionKey, renewalDate, toCredits } from "./credits";

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

const REPLY = {
  kind: "answered",
  claims: [],
  citations: [],
  has_unsupported_claims: false,
  clarification_question: null,
  notice: null,
};

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("creditsLabel (SCRUM-543: the remaining count in Arabic)", () => {
  it.each([
    [0, "انتهت أسئلتك المجانية"],
    [1, "متبقٍ لك سؤال مجاني واحد"],
    [2, "متبقٍ لك سؤالان مجانيان"],
    [3, "متبقٍ لك 3 أسئلة مجانية"],
    [10, "متبقٍ لك 10 أسئلة مجانية"],
    [11, "متبقٍ لك 11 سؤالًا مجانيًا"],
    [29, "متبقٍ لك 29 سؤالًا مجانيًا"],
    [100, "متبقٍ لك 100 سؤال مجاني"],
    [103, "متبقٍ لك 103 أسئلة مجانية"],
  ])("%i", (n, text) => expect(creditsLabel(n)).toBe(text));
});

describe("toCredits (GET /credits)", () => {
  it("a client's balance and renewal date", () => {
    expect(
      toCredits({ balance: 29, monthly_allowance: 30, resets_at: "2026-12-31T22:00:00Z", unlimited: false }),
    ).toEqual({ balance: 29, resetsAt: "2026-12-31T22:00:00Z" });
  });

  it("unlimited accounts have no counter", () => {
    expect(toCredits({ balance: null, monthly_allowance: null, resets_at: null, unlimited: true })).toBeNull();
  });
});

describe("renewalDate", () => {
  it("is the Cairo day, wherever the browser is", () => {
    // 22:00 UTC on 31 December is midnight on 1 January in Cairo.
    expect(renewalDate("2026-12-31T22:00:00Z")).toContain("2027");
  });
});

describe("balanceAfterFailure (docs/credits.md: what is given back)", () => {
  const service = new ChatApiError("service", "تعذّر الرد.", true, "timeout");

  it("nothing was charged: no change", () => {
    expect(balanceAfterFailure(null, false, service)).toBeNull();
  });

  it("an error event gives the credit back, even after some sentences", () => {
    expect(balanceAfterFailure(29, false, service)).toBe(30);
    expect(balanceAfterFailure(29, true, service)).toBe(30);
  });

  it("stopped or cut off before the first sentence: given back", () => {
    expect(balanceAfterFailure(29, false, new DOMException("x", "AbortError"))).toBe(30);
    expect(balanceAfterFailure(29, false, new ChatApiError("network"))).toBe(30);
  });

  it("stopped or cut off after a sentence: stays charged", () => {
    expect(balanceAfterFailure(29, true, new DOMException("x", "AbortError"))).toBe(29);
    expect(balanceAfterFailure(29, true, new ChatApiError("network"))).toBe(29);
  });
});

describe("balanceAfterFailure when the server stopped mid-answer", () => {
  it("stays charged: the server gives it back only after 15 minutes", () => {
    expect(balanceAfterFailure(29, false, new ChatApiError("general"))).toBe(29);
  });
});

describe("newQuestionKey", () => {
  const UUID4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

  it("is a new UUID each time", () => {
    expect(newQuestionKey()).toMatch(UUID4);
    expect(newQuestionKey()).not.toBe(newQuestionKey());
  });

  it("is still a UUID without crypto.randomUUID (plain http on the local network)", () => {
    vi.stubGlobal("crypto", { getRandomValues: crypto.getRandomValues.bind(crypto) });
    expect(newQuestionKey()).toMatch(UUID4);
  });
});

describe("refusals (SCRUM-543)", () => {
  it("402 for a guest: log in", async () => {
    const err = await failure(
      json(402, {
        detail: { code: "credits_exhausted", message_ar: "انتهت.", retryable: false, login_required: true, resets_at: null },
      }),
    );
    expect(err).toMatchObject({ message: "credits_exhausted", messageAr: "انتهت.", resetsAt: null });
  });

  it("402 for an account: the renewal date", async () => {
    const err = await failure(
      json(402, {
        detail: {
          code: "credits_exhausted",
          message_ar: "انتهت.",
          retryable: false,
          login_required: false,
          resets_at: "2026-12-31T22:00:00Z",
        },
      }),
    );
    expect(err).toMatchObject({ message: "credits_exhausted", resetsAt: "2026-12-31T22:00:00Z" });
  });

  it("409 duplicate_request: says a retry is a new question, and offers it", async () => {
    const err = await failure(
      json(409, { detail: { code: "duplicate_request", message_ar: "تم استلام هذا السؤال.", retryable: false } }),
    );
    expect(err.message).toBe("duplicate_request");
    const fields = failedFields(err);
    expect(fields.errorMessage).toContain("سؤال جديد");
    expect(fields.notice).toMatchObject({ retryable: true, showLawyerCta: false });
  });
});

describe("askLegalAssistantStream credits (SCRUM-543)", () => {
  async function ask(events: object[]) {
    vi.stubEnv("NEXT_PUBLIC_API_URL", "http://api.test");
    vi.resetModules();
    const api = await import("./api");
    const body = events.map((e) => JSON.stringify(e)).join("\n") + "\n";
    const fetchMock = vi.fn().mockResolvedValue(new Response(body, { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    const onStarted = vi.fn();
    const result = await api.askLegalAssistantStream("سؤال", null, "t", { onStarted }, undefined, "client", "key-1");
    return { fetchMock, onStarted, result };
  }

  it("sends the question's Idempotency-Key", async () => {
    const { fetchMock } = await ask([
      { type: "started", conversation_id: "c1", credits_remaining: 29 },
      { type: "reply", reply: REPLY, credits_remaining: 29 },
    ]);
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect((init.headers as Record<string, string>)["Idempotency-Key"]).toBe("key-1");
  });

  it("the final reply's balance wins, so a refund shows", async () => {
    const { onStarted, result } = await ask([
      { type: "started", conversation_id: "c1", credits_remaining: 29 },
      { type: "reply", reply: { ...REPLY, kind: "answer_failed" }, credits_remaining: 30 },
    ]);
    expect(onStarted).toHaveBeenCalledWith("c1", 29);
    expect(result.creditsRemaining).toBe(30);
  });

  it("unlimited: null", async () => {
    const { result } = await ask([
      { type: "started", conversation_id: "c1", credits_remaining: null },
      { type: "reply", reply: REPLY, credits_remaining: null },
    ]);
    expect(result.creditsRemaining).toBeNull();
  });
});
