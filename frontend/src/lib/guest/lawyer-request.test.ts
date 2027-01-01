/**
 * #393 (SCRUM-540): a guest who asks for a lawyer logs in, their chat moves to
 * the account (POST /guest/claim, SCRUM-544) and the request starts from it.
 * The backend enforces ownership and roles; these tests fix what the browser
 * sends and what it keeps or drops after each answer (docs/auth.md).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ChatMessage } from "@/lib/chat/types";
import {
  clearLawyerRequest,
  claimForLawyerRequest,
  LAWYER_REQUEST_KEY,
  LAWYER_REQUEST_PATH,
  pathAfterSignIn,
  readLawyerRequest,
  requestMessages,
  saveLawyerRequest,
} from "./lawyer-request";
import { GUEST_TOKEN_KEY, readGuestToken, refreshGuestSession } from "./session";

function memoryStorage(): Storage {
  const data = new Map<string, string>();
  return {
    get length() {
      return data.size;
    },
    clear: () => data.clear(),
    getItem: (k) => data.get(k) ?? null,
    key: (i) => [...data.keys()][i] ?? null,
    removeItem: (k) => void data.delete(k),
    setItem: (k, v) => void data.set(k, String(v)),
  };
}

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

const MESSAGE: ChatMessage = { id: "u1", role: "user", content: "سؤال سري", createdAt: 1, status: "complete" };
const INVALID = { detail: { code: "guest_session_invalid", message_ar: "انتهت جلسة الزائر." } };

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_API_URL", "https://api.test");
  vi.stubGlobal("localStorage", memoryStorage());
  vi.stubGlobal("sessionStorage", memoryStorage());
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  sessionStorage.setItem(GUEST_TOKEN_KEY, "gst_abc");
  saveLawyerRequest("c1", [MESSAGE]);
});

afterEach(() => {
  clearLawyerRequest();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("the pending request (#393)", () => {
  it("stores only the conversation id, never the chat text", () => {
    expect(JSON.parse(sessionStorage.getItem(LAWYER_REQUEST_KEY)!)).toEqual({ conversationId: "c1", claimedBy: null });
    expect(localStorage.length).toBe(0);
    expect(requestMessages()).toEqual([MESSAGE]);
  });

  it("clearing forgets the id and the messages", () => {
    clearLawyerRequest();
    expect(readLawyerRequest()).toBeNull();
    expect(requestMessages()).toEqual([]);
  });

  it("ignores a damaged value", () => {
    sessionStorage.setItem(LAWYER_REQUEST_KEY, "{oops");
    expect(readLawyerRequest()).toBeNull();
    sessionStorage.setItem(LAWYER_REQUEST_KEY, '"text"');
    expect(readLawyerRequest()).toBeNull();
  });
});

describe("pathAfterSignIn (#393)", () => {
  it("a client who came from the gate continues the request", () => {
    expect(pathAfterSignIn({ id: "u1", role: "client" })).toBe(LAWYER_REQUEST_PATH);
    expect(LAWYER_REQUEST_PATH).not.toContain("c1");
  });

  it("a login that didn't come from the gate goes home, and the guest chat stays", () => {
    clearLawyerRequest();
    expect(pathAfterSignIn({ id: "u1", role: "client" })).toBe("/client");
    expect(readGuestToken()).toBe("gst_abc");
  });

  it.each([
    ["lawyer", "/lawyer"],
    ["admin", "/admin"],
  ] as const)("a %s goes to their own home, and the guest chat stays", (role, home) => {
    expect(pathAfterSignIn({ id: "u2", role })).toBe(home);
    expect(readGuestToken()).toBe("gst_abc");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("after a lawyer login, the next client on this tab doesn't get the guest's chat", () => {
    pathAfterSignIn({ id: "u2", role: "lawyer" });
    expect(pathAfterSignIn({ id: "u1", role: "client" })).toBe("/client");
  });
});

describe("a chat already moved to one account (#393)", () => {
  beforeEach(async () => {
    fetchMock.mockResolvedValueOnce(json(200, { conversations_moved: 1 }));
    await claimForLawyerRequest("jwt", "u1");
  });

  it("the same client continues after logging in again", () => {
    expect(pathAfterSignIn({ id: "u1", role: "client" })).toBe(LAWYER_REQUEST_PATH);
  });

  it("another client goes home, and the pending request is dropped", () => {
    expect(pathAfterSignIn({ id: "u2", role: "client" })).toBe("/client");
    expect(readLawyerRequest()).toBeNull();
  });
});

describe("claimForLawyerRequest (#393)", () => {
  it("200: sends both tokens and no body, then drops the guest token and keeps the conversation id", async () => {
    fetchMock.mockResolvedValueOnce(json(200, { conversations_moved: 1 }));

    expect(await claimForLawyerRequest("jwt", "u1")).toEqual({ status: "claimed", conversationId: "c1" });

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("https://api.test/guest/claim");
    expect(init.method).toBe("POST");
    expect(init.body).toBeUndefined();
    expect(init.headers).toMatchObject({ Authorization: "Bearer jwt", "X-Guest-Token": "gst_abc" });
    expect(readGuestToken()).toBeNull();
    expect(readLawyerRequest()).toEqual({ conversationId: "c1", claimedBy: "u1" });
  });

  it("already claimed (page reloaded on the terms screen): no second call", async () => {
    fetchMock.mockResolvedValueOnce(json(200, { conversations_moved: 1 }));
    await claimForLawyerRequest("jwt", "u1");
    expect(await claimForLawyerRequest("jwt", "u1")).toEqual({ status: "claimed", conversationId: "c1" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("two calls at once send one claim", async () => {
    fetchMock.mockResolvedValue(json(200, { conversations_moved: 1 }));
    await Promise.all([claimForLawyerRequest("jwt", "u1"), claimForLawyerRequest("jwt", "u1")]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("401 guest_session_invalid: the chat is gone, not the user's login", async () => {
    fetchMock.mockResolvedValueOnce(json(401, INVALID));
    expect(await claimForLawyerRequest("jwt", "u1")).toEqual({ status: "chat_expired" });
    expect(readGuestToken()).toBeNull();
    expect(readLawyerRequest()).toBeNull();
  });

  it("no guest token left: the chat is gone, nothing is sent", async () => {
    sessionStorage.removeItem(GUEST_TOKEN_KEY);
    expect(await claimForLawyerRequest("jwt", "u1")).toEqual({ status: "chat_expired" });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("401 for the user's own token: log in again, keeping the guest chat", async () => {
    fetchMock.mockResolvedValueOnce(json(401, { detail: "Could not validate credentials" }));
    expect(await claimForLawyerRequest("jwt", "u1")).toEqual({ status: "login_required" });
    expect(readGuestToken()).toBe("gst_abc");
    expect(readLawyerRequest()?.claimedBy).toBeNull();
  });

  it("403 (not a client account): the guest chat stays", async () => {
    fetchMock.mockResolvedValueOnce(json(403, { detail: "Forbidden" }));
    expect(await claimForLawyerRequest("jwt", "u1")).toEqual({ status: "not_client" });
    expect(readGuestToken()).toBe("gst_abc");
  });

  it("429: keeps the guest token and shows the backend's message", async () => {
    fetchMock.mockResolvedValueOnce(
      json(429, { detail: { code: "rate_limited", message_ar: "محاولات كثيرة.", retryable: true } }),
    );
    expect(await claimForLawyerRequest("jwt", "u1")).toEqual({ status: "retry", messageAr: "محاولات كثيرة." });
    expect(readGuestToken()).toBe("gst_abc");
    expect(readLawyerRequest()?.claimedBy).toBeNull();
  });

  it("503: keeps the guest token", async () => {
    fetchMock.mockResolvedValueOnce(json(503, { detail: { code: "guest_session_busy", message_ar: "حاول بعد قليل." } }));
    expect(await claimForLawyerRequest("jwt", "u1")).toEqual({ status: "retry", messageAr: "حاول بعد قليل." });
    expect(readGuestToken()).toBe("gst_abc");
  });

  it("network error: repeats once by itself, then offers a retry with everything kept", async () => {
    fetchMock.mockRejectedValue(new TypeError("fetch failed"));
    expect(await claimForLawyerRequest("jwt", "u1")).toEqual({ status: "retry", network: true });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(readGuestToken()).toBe("gst_abc");

    fetchMock.mockReset().mockResolvedValueOnce(json(200, { conversations_moved: 0 }));
    expect(await claimForLawyerRequest("jwt", "u1")).toEqual({ status: "claimed", conversationId: "c1" });
  });
});

describe("refreshGuestSession, when the gate opens (#393)", () => {
  it("counts as activity with the guest token", async () => {
    fetchMock.mockResolvedValueOnce(json(200, {}));
    expect(await refreshGuestSession("gst_abc")).toBe(true);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("https://api.test/guest/session");
    expect(init.method).toBe("GET");
    expect((init.headers as Record<string, string>).Authorization).toBe("Bearer gst_abc");
  });

  it("false only when the session has ended; a network problem doesn't end it", async () => {
    fetchMock.mockResolvedValueOnce(json(401, INVALID));
    expect(await refreshGuestSession("gst_abc")).toBe(false);
    fetchMock.mockRejectedValueOnce(new TypeError("fetch failed"));
    expect(await refreshGuestSession("gst_abc")).toBe(true);
  });
});
