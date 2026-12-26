/**
 * SCRUM-539: the guest session and the first-question notice. The backend
 * (SCRUM-538) enforces both; these tests fix what the browser sends and how
 * each answer is handled.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  DEVICE_ID_KEY,
  GUEST_TOKEN_KEY,
  GuestError,
  acceptGuestNotice,
  clearGuestToken,
  ensureGuestSession,
  readGuestToken,
} from "./session";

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

const NOTICE = { version: "guest-notice-2026-12-v1", accepted: false };
const STARTED = {
  guest_token: "gst_new",
  token_type: "bearer",
  expires_in: 86400,
  idle_timeout_seconds: 1800,
  notice: NOTICE,
};
const STATUS = {
  expires_at: "2026-12-27T10:00:00Z",
  last_active_at: "2026-12-26T10:00:00Z",
  idle_timeout_seconds: 1800,
  notice: { ...NOTICE, accepted: true },
};
const INVALID = { detail: { code: "guest_session_invalid", message_ar: "انتهت جلسة الزائر." } };

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_API_URL", "https://api.test");
  vi.stubGlobal("localStorage", memoryStorage());
  vi.stubGlobal("sessionStorage", memoryStorage());
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

function call(i: number): { url: string; init: RequestInit } {
  const [url, init] = fetchMock.mock.calls[i] as [string, RequestInit];
  return { url, init };
}

describe("ensureGuestSession (SCRUM-539)", () => {
  it("starts a session with a stable device id and keeps the token in sessionStorage only", async () => {
    fetchMock.mockResolvedValueOnce(json(201, STARTED));

    const result = await ensureGuestSession();

    expect(result).toEqual({ token: "gst_new", notice: NOTICE, expired: false });
    const { url, init } = call(0);
    expect(url).toBe("https://api.test/guest/session");
    expect(init.method).toBe("POST");
    const body = JSON.parse(String(init.body));
    expect(body.device_id).toBe(localStorage.getItem(DEVICE_ID_KEY));
    expect(body.device_id.length).toBeGreaterThanOrEqual(8);
    expect(sessionStorage.getItem(GUEST_TOKEN_KEY)).toBe("gst_new");
    expect(localStorage.getItem(GUEST_TOKEN_KEY)).toBeNull();
  });

  it("reuses the same device id for the next session", async () => {
    localStorage.setItem(DEVICE_ID_KEY, "device-1234567");
    fetchMock.mockResolvedValueOnce(json(201, STARTED));

    await ensureGuestSession();

    expect(JSON.parse(String(call(0).init.body)).device_id).toBe("device-1234567");
  });

  it("resumes a stored session after a reload (notice already accepted)", async () => {
    sessionStorage.setItem(GUEST_TOKEN_KEY, "gst_old");
    fetchMock.mockResolvedValueOnce(json(200, STATUS));

    const result = await ensureGuestSession();

    expect(result).toEqual({ token: "gst_old", notice: STATUS.notice, expired: false });
    const { url, init } = call(0);
    expect(url).toBe("https://api.test/guest/session");
    expect(init.method ?? "GET").toBe("GET");
    expect((init.headers as Record<string, string>).Authorization).toBe("Bearer gst_old");
  });

  it("guest 401: forgets the old token, starts a new session and says the old one expired", async () => {
    sessionStorage.setItem(GUEST_TOKEN_KEY, "gst_old");
    fetchMock.mockResolvedValueOnce(json(401, INVALID)).mockResolvedValueOnce(json(201, STARTED));

    const result = await ensureGuestSession();

    expect(result).toEqual({ token: "gst_new", notice: NOTICE, expired: true });
    expect(readGuestToken()).toBe("gst_new");
  });

  it("429: the backend's Arabic message, retryable", async () => {
    fetchMock.mockResolvedValueOnce(
      json(429, { detail: { code: "rate_limited", message_ar: "محاولات كثيرة.", retryable: true } }),
    );

    const err = await ensureGuestSession().catch((e) => e);

    expect(err).toBeInstanceOf(GuestError);
    expect(err).toMatchObject({ code: "rate_limited", messageAr: "محاولات كثيرة.", retryable: true });
    expect(readGuestToken()).toBeNull();
  });

  it("403 captcha_failed: the backend's Arabic message", async () => {
    fetchMock.mockResolvedValueOnce(
      json(403, { detail: { code: "captcha_failed", message_ar: "تعذّر التحقق.", retryable: true } }),
    );

    const err = await ensureGuestSession().catch((e) => e);

    expect(err).toMatchObject({ code: "captcha_failed", messageAr: "تعذّر التحقق." });
  });

  it("network failure", async () => {
    fetchMock.mockRejectedValueOnce(new TypeError("fetch failed"));

    const err = await ensureGuestSession().catch((e) => e);

    expect(err).toMatchObject({ code: "network", retryable: true });
  });
});

describe("acceptGuestNotice (SCRUM-539)", () => {
  it("sends the exact version the guest was shown, with the guest token", async () => {
    fetchMock.mockResolvedValueOnce(json(200, STATUS));

    await acceptGuestNotice("gst_new", "guest-notice-2026-12-v1");

    const { url, init } = call(0);
    expect(url).toBe("https://api.test/guest/notice");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({ version: "guest-notice-2026-12-v1" });
    expect((init.headers as Record<string, string>).Authorization).toBe("Bearer gst_new");
  });

  it("409 stale_version: the text changed, so it must be shown again", async () => {
    fetchMock.mockResolvedValueOnce(
      json(409, { detail: { code: "stale_version", versions: { guest_notice: "guest-notice-2027-01-v2" } } }),
    );

    const err = await acceptGuestNotice("gst_new", "guest-notice-2026-12-v1").catch((e) => e);

    expect(err).toMatchObject({ code: "stale_version" });
  });

  it("401: the session ended (and the token is forgotten)", async () => {
    sessionStorage.setItem(GUEST_TOKEN_KEY, "gst_new");
    fetchMock.mockResolvedValueOnce(json(401, INVALID));

    const err = await acceptGuestNotice("gst_new", "v1").catch((e) => e);

    expect(err).toMatchObject({ code: "session_invalid" });
    expect(readGuestToken()).toBeNull();
  });
});

describe("clearGuestToken", () => {
  it("removes the token", () => {
    sessionStorage.setItem(GUEST_TOKEN_KEY, "gst_x");
    clearGuestToken();
    expect(readGuestToken()).toBeNull();
  });
});

describe("ensureGuestSession concurrency", () => {
  it("two calls at once start only one session", async () => {
    fetchMock.mockResolvedValue(json(201, STARTED));

    const [a, b] = await Promise.all([ensureGuestSession(), ensureGuestSession()]);

    expect(a).toEqual(b);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
