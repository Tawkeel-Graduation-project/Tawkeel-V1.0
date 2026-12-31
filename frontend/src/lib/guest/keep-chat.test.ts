/**
 * #398 (SCRUM-545): a client who logs in on a tab with a guest chat decides
 * whether to keep it. The backend enforces ownership (POST /guest/claim); these
 * tests fix who is asked, what is sent, and what is kept or dropped.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ChatMessage } from "@/lib/chat/types";
import {
  clearKeptChat,
  forgetGuestChat,
  KEEP_CHAT_PATH,
  keepGuestChat,
  readKeptChat,
  rememberGuestChat,
  shouldAskToKeep,
} from "./keep-chat";
import { clearLawyerRequest, LAWYER_REQUEST_PATH, pathAfterSignIn, saveLawyerRequest } from "./lawyer-request";
import { GUEST_CHAT_KEY, GUEST_TOKEN_KEY, readGuestToken } from "./session";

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

const QUESTION: ChatMessage = { id: "u1", role: "user", content: "سؤال سري", createdAt: 1, status: "complete" };
const ANSWER: ChatMessage = { id: "a1", role: "assistant", content: "جواب", createdAt: 2, status: "complete" };
const CLIENT = { id: "u1", role: "client" } as const;

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_API_URL", "https://api.test");
  vi.stubGlobal("localStorage", memoryStorage());
  vi.stubGlobal("sessionStorage", memoryStorage());
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  sessionStorage.setItem(GUEST_TOKEN_KEY, "gst_abc");
  rememberGuestChat("gst_abc", "c1", [QUESTION, ANSWER]);
});

afterEach(() => {
  forgetGuestChat();
  clearLawyerRequest();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("who is asked (#398)", () => {
  it("a client with a guest chat in this tab", () => {
    expect(pathAfterSignIn(CLIENT)).toBe(KEEP_CHAT_PATH);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("not a guest who asked nothing", () => {
    sessionStorage.removeItem(GUEST_CHAT_KEY);
    expect(pathAfterSignIn(CLIENT)).toBe("/client");
  });

  it("not once the guest session is gone", () => {
    sessionStorage.removeItem(GUEST_TOKEN_KEY);
    expect(shouldAskToKeep(CLIENT)).toBe(false);
  });

  it.each([
    ["lawyer", "/lawyer"],
    ["admin", "/admin"],
  ] as const)("not a %s, and the guest chat is left alone", (role, home) => {
    expect(pathAfterSignIn({ id: "u2", role })).toBe(home);
    expect(readGuestToken()).toBe("gst_abc");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("not a client coming from the lawyer request: that flow is unchanged", () => {
    saveLawyerRequest("c1", [QUESTION]);
    expect(pathAfterSignIn(CLIENT)).toBe(LAWYER_REQUEST_PATH);
  });

  it("not on a damaged value", () => {
    sessionStorage.setItem(GUEST_CHAT_KEY, "{oops");
    expect(shouldAskToKeep(CLIENT)).toBe(false);
  });
});

describe("remembering the chat (#398)", () => {
  it("stores the conversation id, never the chat text", () => {
    expect(JSON.parse(sessionStorage.getItem(GUEST_CHAT_KEY)!)).toEqual({ conversationId: "c1", claimedBy: null });
    expect(localStorage.length).toBe(0);
  });

  it("ignores a chat whose session is no longer this tab's", () => {
    rememberGuestChat("gst_old", "c0", [QUESTION]);
    expect(JSON.parse(sessionStorage.getItem(GUEST_CHAT_KEY)!).conversationId).toBe("c1");
  });
});

describe("keep (#398)", () => {
  it("moves the chat, and only that user's assistant opens it, once", async () => {
    fetchMock.mockResolvedValueOnce(json(200, { conversations_moved: 1 }));
    expect(await keepGuestChat("jwt", "u1")).toEqual({ status: "kept" });

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("https://api.test/guest/claim");
    expect(init.body).toBeUndefined();
    expect(init.headers).toMatchObject({ Authorization: "Bearer jwt", "X-Guest-Token": "gst_abc" });

    expect(readGuestToken()).toBeNull();
    expect(shouldAskToKeep(CLIENT)).toBe(false);
    expect(readKeptChat("u2")).toBeNull();
    expect(readKeptChat("u1")).toEqual({ conversationId: "c1", messages: [QUESTION, ANSWER] });
    clearKeptChat();
    expect(readKeptChat("u1")).toBeNull();
  });

  it("leaves out half-written and failed answers", async () => {
    rememberGuestChat("gst_abc", "c1", [
      QUESTION,
      { ...ANSWER, id: "a2", status: "streaming" },
      { ...ANSWER, id: "a3", status: "error" },
    ]);
    fetchMock.mockResolvedValueOnce(json(200, { conversations_moved: 1 }));
    await keepGuestChat("jwt", "u1");
    expect(readKeptChat("u1")?.messages).toEqual([QUESTION]);
  });

  it("two clicks send one claim", async () => {
    fetchMock.mockResolvedValue(json(200, { conversations_moved: 1 }));
    await Promise.all([keepGuestChat("jwt", "u1"), keepGuestChat("jwt", "u1")]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("asking again after the chat has moved doesn't report it lost", async () => {
    fetchMock.mockResolvedValueOnce(json(200, { conversations_moved: 1 }));
    await keepGuestChat("jwt", "u1");
    expect(await keepGuestChat("jwt", "u1")).toEqual({ status: "kept" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("another user during a move doesn't get its answer", async () => {
    fetchMock.mockResolvedValueOnce(json(200, { conversations_moved: 1 }));
    const [first, second] = await Promise.all([keepGuestChat("jwt", "u1"), keepGuestChat("jwt2", "u2")]);
    expect(first).toEqual({ status: "kept" });
    expect(second).toEqual({ status: "chat_expired" });
    expect(readKeptChat("u1")?.conversationId).toBe("c1");
  });

  it("expired guest session: the chat is dropped and nothing is offered again", async () => {
    fetchMock.mockResolvedValueOnce(json(401, { detail: { code: "guest_session_invalid", message_ar: "انتهت." } }));
    expect(await keepGuestChat("jwt", "u1")).toEqual({ status: "chat_expired" });
    expect(readGuestToken()).toBeNull();
    expect(shouldAskToKeep(CLIENT)).toBe(false);
    expect(readKeptChat("u1")).toBeNull();
  });

  it.each([
    [429, "rate_limited"],
    [503, "guest_session_busy"],
  ])("%s: nothing is lost, and a retry works", async (status, code) => {
    fetchMock.mockResolvedValueOnce(json(status, { detail: { code, message_ar: "حاول بعد قليل." } }));
    expect(await keepGuestChat("jwt", "u1")).toEqual({ status: "retry", messageAr: "حاول بعد قليل." });
    expect(shouldAskToKeep(CLIENT)).toBe(true);
    fetchMock.mockResolvedValueOnce(json(200, { conversations_moved: 1 }));
    expect(await keepGuestChat("jwt", "u1")).toEqual({ status: "kept" });
    expect(readKeptChat("u1")?.messages).toEqual([QUESTION, ANSWER]);
  });

  it("network error: repeated once, then nothing is lost", async () => {
    fetchMock.mockRejectedValue(new TypeError("fetch failed"));
    expect(await keepGuestChat("jwt", "u1")).toEqual({ status: "retry", network: true });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(shouldAskToKeep(CLIENT)).toBe(true);
  });

  it("the user's own login ended: they are asked again after the next one", async () => {
    fetchMock.mockResolvedValueOnce(json(401, { detail: "Could not validate credentials" }));
    expect(await keepGuestChat("jwt", "u1")).toEqual({ status: "login_required" });
    expect(shouldAskToKeep(CLIENT)).toBe(true);
  });
});

describe("don't keep (#398)", () => {
  it("sends nothing and forgets the guest session", () => {
    forgetGuestChat();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(readGuestToken()).toBeNull();
    expect(sessionStorage.length).toBe(0);
    expect(pathAfterSignIn(CLIENT)).toBe("/client");
  });
});
