/** SCRUM-572: how the notification bell talks to the API. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CONSENT_REQUIRED_TITLE_AR, RATE_LIMITED_TITLE_AR, errorCopy } from "@/lib/errors";

const API = "https://api.example.test";

function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

const row = {
  id: "n1",
  type: "request_accepted",
  message: "تم قبول طلبك من أ. محمود.",
  link: "/client/requests",
  target_type: "request",
  target_id: "r1",
  is_read: false,
  created_at: "2026-12-18T09:15:02.123456Z",
};

const fetchMock = vi.fn<typeof fetch>();
let api: typeof import("./api");

beforeEach(async () => {
  vi.stubEnv("NEXT_PUBLIC_API_URL", API);
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockReset();
  vi.resetModules();
  api = await import("./api");
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

describe("calls", () => {
  it("unread count: GET with the user's token, never cached", async () => {
    fetchMock.mockResolvedValue(json(200, { unread: 3 }));
    expect(await api.getUnreadCount("tok", "client")).toBe(3);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`${API}/notifications/unread-count`);
    expect(init).toMatchObject({ method: "GET", cache: "no-store" });
    expect(init?.headers).toMatchObject({ Authorization: "Bearer tok" });
  });

  it("list: maps the rows and passes the cursor for the next page", async () => {
    fetchMock.mockImplementation(async () => json(200, { items: [row], next_before: "n1" }));
    const page = await api.listNotifications("tok", "client");
    expect(page).toEqual({
      items: [
        { id: "n1", message: row.message, link: "/client/requests", isRead: false, createdAt: row.created_at },
      ],
      nextBefore: "n1",
    });
    await api.listNotifications("tok", "client", "n1");
    expect(fetchMock.mock.calls[0][0]).toBe(`${API}/notifications`);
    expect(fetchMock.mock.calls[1][0]).toBe(`${API}/notifications?before=n1`);
  });

  it("read and read-all are POSTs", async () => {
    fetchMock.mockImplementation(async () => json(200, {}));
    await api.markNotificationRead("tok", "client", "n1");
    await api.markAllNotificationsRead("tok", "client");
    expect(fetchMock.mock.calls.map(([url, init]) => [url, init?.method])).toEqual([
      [`${API}/notifications/n1/read`, "POST"],
      [`${API}/notifications/read-all`, "POST"],
    ]);
  });
});

describe("errors", () => {
  it("network failure and 401 use the standard error kinds", async () => {
    fetchMock.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await expect(api.getUnreadCount("tok", "client")).rejects.toMatchObject({ kind: "network" });
    fetchMock.mockResolvedValueOnce(json(401, { detail: "x" }));
    await expect(api.getUnreadCount("tok", "client")).rejects.toMatchObject({ kind: "unauthorized" });
  });

  it("429 keeps Retry-After and says the service is busy", async () => {
    fetchMock.mockResolvedValue(json(429, { detail: { code: "rate_limited" } }, { "Retry-After": "40" }));
    const err = await api.listNotifications("tok", "client").catch((e: unknown) => e);
    expect(err).toMatchObject({ retryAfter: 40 });
    expect(api.notificationsErrorCopy(err).title).toBe(RATE_LIMITED_TITLE_AR);
  });

  it("403 consent_required is explained, not shown as a missing permission", async () => {
    fetchMock.mockResolvedValue(json(403, { detail: { code: "consent_required", missing: ["terms"] } }));
    const err = await api.listNotifications("tok", "client").catch((e: unknown) => e);
    expect(api.notificationsErrorCopy(err).title).toBe(CONSENT_REQUIRED_TITLE_AR);
  });

  it("only opening the list asks for consent; the background count never does", async () => {
    const dispatchEvent = vi.fn();
    vi.stubGlobal("window", { dispatchEvent });
    fetchMock.mockImplementation(async () => json(403, { detail: { code: "consent_required" } }));
    await api.getUnreadCount("tok", "client").catch(() => {});
    expect(dispatchEvent).not.toHaveBeenCalled();
    await api.listNotifications("tok", "client").catch(() => {});
    expect(dispatchEvent).toHaveBeenCalledTimes(1);
  });

  it("anything else falls back to the standard copy", () => {
    expect(api.notificationsErrorCopy(new Error("x"))).toEqual(errorCopy.unknown);
  });
});

describe("safeLink (each notification opens a page inside the app)", () => {
  it("keeps in-app paths", () => {
    expect(api.safeLink("/lawyer/requests/r1", "lawyer")).toBe("/lawyer/requests/r1");
  });

  it.each(["https://evil.test", "//evil.test", "/\\evil.test", "/\t/evil.test", "javascript:alert(1)", ""])(
    "%j goes to the role's home instead",
    (link) => {
      expect(api.safeLink(link, "client")).toBe("/client");
    },
  );
});

describe("badgeText", () => {
  it("shows the number, capped at 99+", () => {
    expect(api.badgeText(1)).toBe("1");
    expect(api.badgeText(99)).toBe("99");
    expect(api.badgeText(100)).toBe("99+");
  });
});

describe("practice mode (no backend)", () => {
  it("reads and marks sample notifications without any request", async () => {
    vi.stubEnv("NEXT_PUBLIC_API_URL", "");
    vi.resetModules();
    const practice = await import("./api");
    const before = await practice.getUnreadCount(null, "client");
    expect(before).toBeGreaterThan(0);
    const { items } = await practice.listNotifications(null, "client");
    await practice.markNotificationRead(null, "client", items.find((n) => !n.isRead)!.id);
    expect(await practice.getUnreadCount(null, "client")).toBe(before - 1);
    await practice.markAllNotificationsRead(null, "client");
    expect(await practice.getUnreadCount(null, "client")).toBe(0);
    expect(await practice.getUnreadCount(null, "lawyer")).toBeGreaterThan(0);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
