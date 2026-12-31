// @vitest-environment happy-dom
import { StrictMode } from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Role } from "@/lib/auth/types";
import { forgetGuestChat, rememberGuestChat } from "@/lib/guest/keep-chat";
import { GUEST_TOKEN_KEY, readGuestToken } from "@/lib/guest/session";

const router = { replace: vi.fn(), push: vi.fn() };
const signOut = vi.fn();
let auth: { user: { id: string; role: Role } | null; token: string | null; status: string; signOut: () => void };

vi.mock("next/navigation", () => ({ useRouter: () => router }));
vi.mock("@/lib/auth/auth-context", () => ({ useAuth: () => auth }));

const { KeepGuestChat } = await import("./keep-guest-chat");
const { ClientChat } = await import("@/components/chat/client-chat");

const fetchMock = vi.fn();
const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

const show = () =>
  render(
    <StrictMode>
      <KeepGuestChat />
    </StrictMode>,
  );
const keepButton = () => screen.findByRole("button", { name: "الاحتفاظ بالمحادثة" });

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_API_URL", "https://api.test");
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockReset();
  router.replace.mockReset();
  signOut.mockReset();
  sessionStorage.clear();
  auth = { user: { id: "u1", role: "client" }, token: "jwt", status: "authenticated", signOut };
  sessionStorage.setItem(GUEST_TOKEN_KEY, "gst_abc");
  rememberGuestChat("gst_abc", "c1", [
    { id: "q1", role: "user", content: "سؤال الزائر", createdAt: 1, status: "complete" },
  ]);
});

afterEach(() => {
  cleanup();
  forgetGuestChat();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("KeepGuestChat (#398)", () => {
  it("moves nothing before the client answers", async () => {
    show();
    await keepButton();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(router.replace).not.toHaveBeenCalled();
  });

  it("keep: moves the chat, then the assistant opens it", async () => {
    fetchMock.mockResolvedValueOnce(json(200, { conversations_moved: 1 }));
    const view = show();
    fireEvent.click(await keepButton());
    await waitFor(() => expect(router.replace).toHaveBeenCalledWith("/client/assistant"));
    expect(router.replace).toHaveBeenCalledTimes(1);
    view.unmount();

    fetchMock.mockResolvedValue(json(200, {}));
    render(
      <StrictMode>
        <ClientChat />
      </StrictMode>,
    );
    expect(screen.getByText("سؤال الزائر")).toBeTruthy();
  });

  it("back on the page while the chat is moving: waits, then opens the assistant", async () => {
    let answer!: (r: Response) => void;
    fetchMock.mockReturnValueOnce(new Promise<Response>((r) => (answer = r)));
    const first = show();
    fireEvent.click(await keepButton());
    first.unmount();
    show();
    const discard = (await screen.findByRole("button", { name: "عدم الاحتفاظ بها" })) as HTMLButtonElement;
    await waitFor(() => expect(discard.disabled).toBe(true));
    answer(json(200, { conversations_moved: 1 }));
    await waitFor(() => expect(router.replace).toHaveBeenCalledWith("/client/assistant"));
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("don't keep: sends nothing, forgets the session and goes home", async () => {
    show();
    fireEvent.click(await screen.findByRole("button", { name: "عدم الاحتفاظ بها" }));
    expect(router.replace).toHaveBeenCalledWith("/client");
    expect(fetchMock).not.toHaveBeenCalled();
    expect(readGuestToken()).toBeNull();
  });

  it("try later: shows the backend's message and keeps both choices", async () => {
    fetchMock.mockResolvedValueOnce(json(503, { detail: { code: "guest_session_busy", message_ar: "حاول بعد قليل." } }));
    show();
    fireEvent.click(await keepButton());
    expect((await screen.findByRole("alert")).textContent).toContain("حاول بعد قليل.");
    expect(await keepButton()).toBeTruthy();
    expect(readGuestToken()).toBe("gst_abc");
  });

  it("expired: says the chat is gone and doesn't log the client out", async () => {
    fetchMock.mockResolvedValueOnce(json(401, { detail: { code: "guest_session_invalid" } }));
    show();
    fireEvent.click(await keepButton());
    expect(await screen.findByText("انتهت محادثتك السابقة")).toBeTruthy();
    expect(signOut).not.toHaveBeenCalled();
    expect(router.replace).not.toHaveBeenCalled();
  });

  it.each([
    ["lawyer", "/lawyer"],
    ["admin", "/admin"],
  ] as const)("a %s who opens the page is sent home, not asked", async (role, home) => {
    auth.user = { id: "u2", role };
    show();
    await waitFor(() => expect(router.replace).toHaveBeenCalledWith(home));
    expect(screen.queryByRole("button")).toBeNull();
    expect(readGuestToken()).toBe("gst_abc");
  });
});
