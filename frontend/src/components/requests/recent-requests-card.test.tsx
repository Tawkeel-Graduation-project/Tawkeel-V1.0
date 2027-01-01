// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ClientRequest } from "@/lib/intake/api";

const listClientRequests = vi.fn<(token: string | null) => Promise<ClientRequest[]>>();

vi.mock("@/lib/auth/auth-context", () => ({
  useAuth: () => ({ token: "test-token" }),
}));

vi.mock("@/lib/intake/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/intake/api")>();
  return { ...actual, listClientRequests: (token: string | null) => listClientRequests(token) };
});

const { RecentRequestsCard, RECENT_REQUESTS_LIMIT } = await import("./recent-requests-card");

function request(overrides: Partial<ClientRequest> = {}): ClientRequest {
  return {
    id: "r1",
    intakeId: "i1",
    lawyerId: "l1",
    lawyerName: "أ. سارة",
    niche: null,
    status: "accepted",
    createdAt: "2026-12-06T10:00:00Z",
    respondedAt: null,
    declineReason: null,
    declinedBySystem: false,
    ...overrides,
  };
}

afterEach(cleanup);

beforeEach(() => {
  listClientRequests.mockReset();
});

describe("RecentRequestsCard (SCRUM-606)", () => {
  it("loads the client's requests with their token", async () => {
    listClientRequests.mockResolvedValue([]);
    render(<RecentRequestsCard />);
    expect(screen.getByRole("status")).toBeTruthy();
    await screen.findByText("لا توجد طلبات بعد");
    expect(listClientRequests).toHaveBeenCalledWith("test-token");
  });

  it("shows the empty state only when there are no requests", async () => {
    listClientRequests.mockResolvedValue([]);
    render(<RecentRequestsCard />);
    expect(await screen.findByText("لا توجد طلبات بعد")).toBeTruthy();
    expect(screen.getByRole("link", { name: "اطلب محاميًا" }).getAttribute("href")).toBe("/client/requests");
    expect(screen.queryByRole("list")).toBeNull();
  });

  it("shows an accepted request with its status and a link to its page", async () => {
    listClientRequests.mockResolvedValue([request()]);
    render(<RecentRequestsCard />);
    const list = await screen.findByRole("list", { name: "طلباتك الأخيرة" });
    expect(screen.queryByText("لا توجد طلبات بعد")).toBeNull();
    const item = within(list).getByRole("listitem");
    expect(item.textContent).toContain("أ. سارة");
    expect(item.querySelector('[data-request-status="accepted"]')).toBeTruthy();
    expect(within(item).getByRole("link").getAttribute("href")).toBe("/client/requests/i1");
  });

  it("shows only the newest requests and links to all of them", async () => {
    const many = Array.from({ length: RECENT_REQUESTS_LIMIT + 2 }, (_, i) =>
      request({ id: `r${i}`, intakeId: `i${i}`, status: i === 0 ? "sent" : "declined" }),
    );
    listClientRequests.mockResolvedValue(many);
    render(<RecentRequestsCard />);
    const list = await screen.findByRole("list", { name: "طلباتك الأخيرة" });
    const items = within(list).getAllByRole("listitem");
    expect(items).toHaveLength(RECENT_REQUESTS_LIMIT);
    // The list arrives newest first; the card keeps that order.
    expect(items[0].getAttribute("data-request")).toBe("r0");
    expect(items[0].querySelector('[data-request-status="sent"]')).toBeTruthy();
    expect(screen.getByRole("link", { name: "عرض كل الطلبات" }).getAttribute("href")).toBe("/client/requests");
  });

  it("labels a request the platform closed apart from a lawyer's refusal", async () => {
    listClientRequests.mockResolvedValue([request({ status: "declined", declinedBySystem: true })]);
    render(<RecentRequestsCard />);
    const list = await screen.findByRole("list", { name: "طلباتك الأخيرة" });
    expect(within(list).getByText("غير متاح")).toBeTruthy();
    expect(within(list).queryByText("مرفوض")).toBeNull();
  });

  it("does not link a request that has no request page", async () => {
    listClientRequests.mockResolvedValue([request({ intakeId: null, lawyerName: null })]);
    render(<RecentRequestsCard />);
    const list = await screen.findByRole("list", { name: "طلباتك الأخيرة" });
    const item = within(list).getByRole("listitem");
    expect(item.textContent).toContain("طلب إلى محامٍ");
    expect(within(item).queryByRole("link")).toBeNull();
  });

  it("shows an error with a retry that loads again", async () => {
    listClientRequests.mockRejectedValueOnce(new Error("network down")).mockResolvedValueOnce([request()]);
    render(<RecentRequestsCard />);
    expect(await screen.findByText("تعذّر تحميل طلباتك")).toBeTruthy();
    expect(screen.queryByText("لا توجد طلبات بعد")).toBeNull();
    fireEvent.click(screen.getByRole("button"));
    await screen.findByRole("list", { name: "طلباتك الأخيرة" });
    await waitFor(() => expect(listClientRequests).toHaveBeenCalledTimes(2));
  });

  it("re-reads the statuses when the tab regains focus, without the loading state", async () => {
    listClientRequests
      .mockResolvedValueOnce([request({ status: "sent" })])
      .mockResolvedValueOnce([request({ status: "accepted" })]);
    const { container } = render(<RecentRequestsCard />);
    await screen.findByRole("list", { name: "طلباتك الأخيرة" });
    fireEvent.focus(window);
    expect(screen.queryByRole("status")).toBeNull();
    await waitFor(() => expect(container.querySelector('[data-request-status="accepted"]')).toBeTruthy());
    expect(container.querySelector('[data-request-status="sent"]')).toBeNull();
  });

  it("keeps the shown list when a background refresh fails", async () => {
    listClientRequests.mockResolvedValueOnce([request()]).mockRejectedValueOnce(new Error("network down"));
    render(<RecentRequestsCard />);
    await screen.findByRole("list", { name: "طلباتك الأخيرة" });
    fireEvent.focus(window);
    await waitFor(() => expect(listClientRequests).toHaveBeenCalledTimes(2));
    await Promise.resolve();
    expect(screen.getByRole("list", { name: "طلباتك الأخيرة" })).toBeTruthy();
    expect(screen.queryByText("تعذّر تحميل طلباتك")).toBeNull();
  });
});
