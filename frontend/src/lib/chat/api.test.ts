/**
 * SCRUM-615: the chat's error shapes stay fixed. Each backend failure the
 * chat can meet ends in Arabic text with the right title and actions.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  CONSENT_REQUIRED_MESSAGE_AR,
  CONSENT_REQUIRED_TITLE_AR,
  RATE_LIMITED_TITLE_AR,
  RATE_LIMIT_MESSAGE_AR,
  USER_LIMIT_TITLE_AR,
  chatNoticeCopy,
} from "@/lib/errors";
import { ChatApiError, failedFields, failure, serviceError, showsErrorBar } from "./api";
import type { ChatMessage } from "./types";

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
    ["rate_limited", true, RATE_LIMITED_TITLE_AR, true, false],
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

  it("consent_required: consent title, no retry before consent, no lawyer button", () => {
    const fields = failedFields(new ChatApiError("consent_required", CONSENT_REQUIRED_MESSAGE_AR, true, "consent_required"));
    expect(fields).toMatchObject({
      errorTitle: CONSENT_REQUIRED_TITLE_AR,
      errorMessage: CONSENT_REQUIRED_MESSAGE_AR,
      notice: { retryable: false, showLawyerCta: false },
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
  const REPLY = {
    kind: "answer",
    claims: [{ text: "للعامل الحق في إجازة سنوية.", source_ids: ["م 47"], supported: true }],
    citations: [],
    has_unsupported_claims: false,
    clarification_question: null,
    notice: null,
  };

  /**
   * A fake response body. It sends `lines`, then by default hangs like an
   * open connection; `end: "close"` closes it, `end: "fail"` breaks the
   * connection on the next read.
   */
  async function streamWith(lines: string[], end: "hang" | "close" | "fail" = "hang") {
    vi.stubEnv("NEXT_PUBLIC_API_URL", "http://api.test");
    vi.resetModules();
    const { askLegalAssistantStream } = await import("./api");
    const encoder = new TextEncoder();
    const sourceCancel = vi.fn();
    const readerCancel = vi.spyOn(ReadableStreamDefaultReader.prototype, "cancel");
    let sent = false;
    const body = new ReadableStream<Uint8Array>({
      pull(controller) {
        if (!sent) {
          sent = true;
          if (lines.length) controller.enqueue(encoder.encode(lines.map((l) => `${l}\n`).join("")));
          return;
        }
        if (end === "close") controller.close();
        if (end === "fail") controller.error(new TypeError("network connection lost"));
      },
      cancel: sourceCancel,
    });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(body, { status: 200 })));
    return { ask: () => askLegalAssistantStream("سؤال", null, "token", {}), sourceCancel, readerCancel };
  }

  afterEach(() => vi.unstubAllEnvs());

  it("an error event throws the backend's message and cancels the reader", async () => {
    const { ask, sourceCancel } = await streamWith([
      JSON.stringify({ type: "started", conversation_id: "c1" }),
      JSON.stringify({ type: "error", error: { code: "timeout", message_ar: "انتهت المهلة.", retryable: true } }),
    ]);
    await expect(ask()).rejects.toMatchObject({ message: "service", messageAr: "انتهت المهلة.", code: "timeout" });
    expect(sourceCancel).toHaveBeenCalledOnce();
  });

  it("an error event without a message is a general error, reader still cancelled", async () => {
    const { ask, sourceCancel } = await streamWith([JSON.stringify({ type: "error", error: {} })]);
    await expect(ask()).rejects.toMatchObject({ message: "general" });
    expect(sourceCancel).toHaveBeenCalledOnce();
  });

  it("SCRUM-617: a reply returns the answer and releases the open connection", async () => {
    const { ask, sourceCancel } = await streamWith([
      JSON.stringify({ type: "started", conversation_id: "c1" }),
      JSON.stringify({ type: "reply", reply: REPLY }),
    ]);
    const result = await ask();
    expect(result.conversationId).toBe("c1");
    expect(result.fields.content).toBe("للعامل الحق في إجازة سنوية.");
    expect(sourceCancel).toHaveBeenCalledOnce();
  });

  it("SCRUM-617: a stream that ends without a reply is a general error, reader released", async () => {
    const { ask, readerCancel } = await streamWith([JSON.stringify({ type: "started", conversation_id: "c1" })], "close");
    await expect(ask()).rejects.toMatchObject({ message: "general" });
    expect(readerCancel).toHaveBeenCalledOnce();
  });

  it("SCRUM-617: a malformed line is the general error, not a network error", async () => {
    const { ask, sourceCancel } = await streamWith(["{not json"]);
    await expect(ask()).rejects.toMatchObject({ message: "general" });
    expect(sourceCancel).toHaveBeenCalledOnce();
  });

  it("SCRUM-617: a reply with the wrong shape is the general error", async () => {
    const { ask } = await streamWith([JSON.stringify({ type: "reply", reply: { kind: "answer" } })]);
    await expect(ask()).rejects.toMatchObject({ message: "general" });
  });

  it("SCRUM-617: a connection that breaks while reading is still a network error", async () => {
    const { ask, readerCancel } = await streamWith([JSON.stringify({ type: "started", conversation_id: "c1" })], "fail");
    await expect(ask()).rejects.toMatchObject({ message: "network" });
    expect(readerCancel).toHaveBeenCalledOnce();
  });
});

describe("showsErrorBar", () => {
  const OFFLINE_AR = "تعذّر إرسال السؤال؛ أنت غير متصل بالإنترنت حالياً.";
  const failed: ChatMessage = {
    id: "a1",
    role: "assistant",
    content: "",
    createdAt: 0,
    status: "error",
    errorType: "general",
    errorMessage: "حدث خطأ غير متوقع أثناء معالجة السؤال القانوني.",
  };

  it("no bar without an error", () => {
    expect(showsErrorBar(null, failed)).toBe(false);
  });

  it("no bar for the failed answer's own message: its card shows it", () => {
    expect(showsErrorBar(failed.errorMessage!, failed)).toBe(false);
  });

  it("the offline message after a failed answer still shows", () => {
    expect(showsErrorBar(OFFLINE_AR, failed)).toBe(true);
  });

  it("an error with no failed answer shows", () => {
    expect(showsErrorBar(OFFLINE_AR, undefined)).toBe(true);
    expect(showsErrorBar(OFFLINE_AR, { ...failed, status: "complete" })).toBe(true);
  });
});
