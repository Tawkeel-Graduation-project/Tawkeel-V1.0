/**
 * SCRUM-615: the chat's error shapes stay fixed. Each backend failure the
 * chat can meet ends in Arabic text with the right title and actions.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  CONSENT_REQUIRED_MESSAGE_AR,
  CONSENT_REQUIRED_TITLE_AR,
  RATE_LIMIT_MESSAGE_AR,
  USER_LIMIT_TITLE_AR,
  chatNoticeCopy,
} from "@/lib/errors";
import { ChatApiError, failedFields, failure, serviceError } from "./api";

const OUTAGE_TITLE = chatNoticeCopy.temporarily_unavailable.title;
const BUDGET_AR = "المساعد القانوني متوقف مؤقتاً هذا الشهر.";
const DAILY_AR = "وصلت إلى الحد اليومي لاستخدام المساعد. حاول غداً.";
const RATE_AR = "طلبات كثيرة. انتظر دقيقة.";

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("serviceError", () => {
  it("reads code, message_ar and retryable", () => {
    const err = serviceError({ code: "timeout", message_ar: "انتهت المهلة.", retryable: true });
    expect(err).toBeInstanceOf(ChatApiError);
    expect(err).toMatchObject({ message: "service", messageAr: "انتهت المهلة.", retryable: true, code: "timeout" });
  });

  it("is null without an Arabic message", () => {
    expect(serviceError(null)).toBeNull();
    expect(serviceError({ code: "timeout" })).toBeNull();
    expect(serviceError({ message_ar: "   " })).toBeNull();
    expect(serviceError({ message_ar: 42 })).toBeNull();
  });

  it("ignores fields of the wrong type", () => {
    const err = serviceError({ message_ar: "خطأ", retryable: "yes", code: 7 });
    expect(err).toMatchObject({ messageAr: "خطأ", retryable: undefined, code: undefined });
  });
});

describe("failure", () => {
  it("503 budget_exceeded: the backend's message, no retry", async () => {
    const err = await failure(json(503, { detail: { code: "budget_exceeded", message_ar: BUDGET_AR, retryable: false } }));
    expect(err).toMatchObject({ message: "service", messageAr: BUDGET_AR, retryable: false, code: "budget_exceeded" });
  });

  it("429 user_limit_reached: the backend's message, no retry", async () => {
    const err = await failure(json(429, { detail: { code: "user_limit_reached", message_ar: DAILY_AR, retryable: false } }));
    expect(err).toMatchObject({ message: "service", messageAr: DAILY_AR, retryable: false, code: "user_limit_reached" });
  });

  it("429 with a string detail (AI rate limit): our own Arabic message", async () => {
    const err = await failure(json(429, { detail: "AI rate limit exceeded" }));
    expect(err).toMatchObject({ message: "service", messageAr: RATE_LIMIT_MESSAGE_AR, retryable: true, code: "rate_limited" });
  });

  it("429 with the structured detail from #31: the backend's message", async () => {
    const err = await failure(json(429, { detail: { code: "rate_limited", message_ar: RATE_AR, retryable: true } }));
    expect(err).toMatchObject({ message: "service", messageAr: RATE_AR, retryable: true, code: "rate_limited" });
  });

  it("403 consent_required: a consent message, and the consent gate is told", async () => {
    const dispatch = vi.fn();
    vi.stubGlobal("window", { dispatchEvent: dispatch });
    const err = await failure(json(403, { detail: { code: "consent_required", missing: ["terms"], versions: {} } }));
    expect(err).toMatchObject({
      message: "consent_required",
      messageAr: CONSENT_REQUIRED_MESSAGE_AR,
      code: "consent_required",
    });
    expect(dispatch).toHaveBeenCalledOnce();
  });

  it("another 403 is not a consent error", async () => {
    const err = await failure(json(403, { detail: "Forbidden" }));
    expect(err.message).toBe("general");
  });

  it("401: unauthorized", async () => {
    expect((await failure(json(401, { detail: "Not authenticated" }))).message).toBe("unauthorized");
  });

  it("a body that isn't JSON: general", async () => {
    const err = await failure(new Response("<html>Bad gateway</html>", { status: 502 }));
    expect(err).toMatchObject({ message: "general", messageAr: undefined });
  });
});

describe("failedFields", () => {
  const service = (code: string, retryable?: boolean) => new ChatApiError("service", "رسالة الخادم", retryable, code);

  it.each([
    ["temporarily_unavailable", true, OUTAGE_TITLE, true, true],
    ["timeout", true, OUTAGE_TITLE, true, true],
    ["configuration_error", false, OUTAGE_TITLE, false, true],
    ["budget_exceeded", false, OUTAGE_TITLE, false, false],
    ["budget_exceeded", undefined, OUTAGE_TITLE, false, false],
    ["rate_limited", true, "تمهّل قليلاً", true, false],
    ["user_limit_reached", false, USER_LIMIT_TITLE_AR, false, false],
    ["invalid_request", false, "تعذّر معالجة السؤال", false, false],
    ["something_new", undefined, OUTAGE_TITLE, true, true],
  ])("%s: title and actions", (code, backendRetryable, title, retryable, showLawyerCta) => {
    const fields = failedFields(service(code, backendRetryable));
    expect(fields.errorTitle).toBe(title);
    expect(fields.errorMessage).toBe("رسالة الخادم");
    expect(fields.notice).toMatchObject({ message: "رسالة الخادم", retryable, showLawyerCta });
  });

  it("rate_limited is never a lawyer case, even if the backend says not retryable", () => {
    expect(failedFields(service("rate_limited", false)).notice?.showLawyerCta).toBe(false);
  });

  it("consent_required: consent title, retry, no lawyer button", () => {
    const fields = failedFields(new ChatApiError("consent_required", CONSENT_REQUIRED_MESSAGE_AR, true, "consent_required"));
    expect(fields).toMatchObject({
      errorTitle: CONSENT_REQUIRED_TITLE_AR,
      errorMessage: CONSENT_REQUIRED_MESSAGE_AR,
      notice: { retryable: true, showLawyerCta: false },
    });
  });

  it.each([
    [new ChatApiError("network"), "network"],
    [new ChatApiError("unauthorized"), "general"],
    [new ChatApiError("general"), "general"],
    [new Error("boom"), "general"],
  ])("fixed Arabic text for %o", (err, errorType) => {
    const fields = failedFields(err);
    expect(fields.errorType).toBe(errorType);
    expect(fields.errorMessage).toMatch(/[؀-ۿ]/);
    expect(fields.notice).toBeUndefined();
  });
});

describe("askLegalAssistantStream", () => {
  async function streamWith(lines: string[]) {
    vi.stubEnv("NEXT_PUBLIC_API_URL", "http://api.test");
    vi.resetModules();
    const { askLegalAssistantStream } = await import("./api");
    const encoder = new TextEncoder();
    const cancel = vi.fn();
    let sent = false;
    const body = new ReadableStream<Uint8Array>({
      pull(controller) {
        // Send the events once, then hang like an open connection would.
        if (!sent) {
          sent = true;
          controller.enqueue(encoder.encode(lines.map((l) => `${l}\n`).join("")));
        }
      },
      cancel,
    });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(body, { status: 200 })));
    return { ask: () => askLegalAssistantStream("سؤال", null, "token", {}), cancel };
  }

  afterEach(() => vi.unstubAllEnvs());

  it("an error event throws the backend's message and cancels the reader", async () => {
    const { ask, cancel } = await streamWith([
      JSON.stringify({ type: "started", conversation_id: "c1" }),
      JSON.stringify({ type: "error", error: { code: "timeout", message_ar: "انتهت المهلة.", retryable: true } }),
    ]);
    await expect(ask()).rejects.toMatchObject({ message: "service", messageAr: "انتهت المهلة.", code: "timeout" });
    expect(cancel).toHaveBeenCalledOnce();
  });

  it("an error event without a message is a general error, reader still cancelled", async () => {
    const { ask, cancel } = await streamWith([JSON.stringify({ type: "error", error: {} })]);
    await expect(ask()).rejects.toMatchObject({ message: "general" });
    expect(cancel).toHaveBeenCalledOnce();
  });
});
