/** SCRUM-563: how the verify-email and reset-password screens talk to the API. */
import { describe, expect, it, vi } from "vitest";
import {
  EMAIL_SENT_MESSAGE,
  EmailFlowError,
  emailFlowErrorMessage,
  forgotPassword,
  MAX_TOKEN_LENGTH,
  resendVerification,
  takeTokenFromLocation,
  toEmailFlowError,
} from "./account-email";
import { PASSWORD_MAX, resetPasswordErrors } from "./validation";

function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json", ...headers } });
}

describe("toEmailFlowError", () => {
  it("SCRUM-499: an expired, reused or unknown link is invalid_token", async () => {
    const err = await toEmailFlowError(
      json(400, { detail: { code: "invalid_or_expired_token", message_ar: "…" } }),
    );
    expect(err.code).toBe("invalid_token");
  });

  it("a 400 with another body is not treated as a bad link", async () => {
    expect((await toEmailFlowError(json(400, { detail: "x" }))).code).toBe("unknown");
  });

  it("a token the schema refuses (422) is invalid", async () => {
    expect((await toEmailFlowError(json(422, { detail: [] }))).code).toBe("invalid");
  });

  it("429 is rate_limited and keeps Retry-After", async () => {
    const err = await toEmailFlowError(json(429, { detail: {} }, { "Retry-After": "120" }));
    expect(err.code).toBe("rate_limited");
    expect(err.retryAfter).toBe(120);
    expect(emailFlowErrorMessage(err)).toContain("2 دقيقة");
  });

  it("429 without a usable Retry-After has no wait time", async () => {
    const err = await toEmailFlowError(json(429, {}, { "Retry-After": "soon" }));
    expect(err.retryAfter).toBeNull();
  });

  it("anything else is unknown, and every code has Arabic copy", async () => {
    expect((await toEmailFlowError(json(500, {}))).code).toBe("unknown");
    for (const code of ["invalid_token", "invalid", "rate_limited", "network", "unknown"] as const) {
      expect(emailFlowErrorMessage(new EmailFlowError(code))).toMatch(/[\u0600-\u06FF]/);
    }
    expect(emailFlowErrorMessage(new Error("x"))).toBe(emailFlowErrorMessage(new EmailFlowError("unknown")));
  });
});

describe("takeTokenFromLocation (token leaves the address bar)", () => {
  function fakeHistory() {
    return { replaceState: vi.fn() };
  }

  it("returns the token and removes only it from the URL", () => {
    const history = fakeHistory();
    const token = takeTokenFromLocation(
      { pathname: "/reset-password", search: "?token=abc.DEF_123&x=1", hash: "" },
      history,
    );
    expect(token).toBe("abc.DEF_123");
    expect(history.replaceState).toHaveBeenCalledWith(null, "", "/reset-password?x=1");
  });

  it("leaves a clean path when the token was the only parameter", () => {
    const history = fakeHistory();
    takeTokenFromLocation({ pathname: "/verify-email", search: "?token=t", hash: "" }, history);
    expect(history.replaceState).toHaveBeenCalledWith(null, "", "/verify-email");
  });

  it("no token: returns null and doesn't touch history", () => {
    const history = fakeHistory();
    expect(takeTokenFromLocation({ pathname: "/verify-email", search: "", hash: "" }, history)).toBeNull();
    expect(history.replaceState).not.toHaveBeenCalled();
  });

  it("passes null state so Next's router also drops the token", () => {
    const history = fakeHistory();
    takeTokenFromLocation({ pathname: "/verify-email", search: "?token=t", hash: "" }, history);
    expect(history.replaceState.mock.calls[0][0]).toBeNull();
  });

  it("a token longer than the API allows is a broken link: null, and still removed", () => {
    const history = fakeHistory();
    const long = "a".repeat(MAX_TOKEN_LENGTH + 1);
    expect(takeTokenFromLocation({ pathname: "/reset-password", search: `?token=${long}`, hash: "" }, history)).toBeNull();
    expect(history.replaceState).toHaveBeenCalledWith(null, "", "/reset-password");
    expect(
      takeTokenFromLocation({ pathname: "/reset-password", search: `?token=${"a".repeat(MAX_TOKEN_LENGTH)}`, hash: "" }, fakeHistory()),
    ).toHaveLength(MAX_TOKEN_LENGTH);
  });

  it("an empty token is null but is still removed from the URL", () => {
    const history = fakeHistory();
    expect(takeTokenFromLocation({ pathname: "/verify-email", search: "?token=", hash: "" }, history)).toBeNull();
    expect(history.replaceState).toHaveBeenCalled();
  });
});

describe("SCRUM-499: forgot-password and resend never reveal whether an email exists", () => {
  // Practice mode (no NEXT_PUBLIC_API_URL): same result for any address.
  it("resolves the same way for any email, and the UI shows one fixed message", async () => {
    await expect(forgotPassword("client@example.com")).resolves.toBeUndefined();
    await expect(forgotPassword("nobody-here@example.com")).resolves.toBeUndefined();
    await expect(resendVerification("nobody-here@example.com")).resolves.toBeUndefined();
    expect(EMAIL_SENT_MESSAGE).toContain("إذا كان هذا البريد مسجلًا");
  });
});

describe("resetPasswordErrors", () => {
  it("accepts a valid, matching password", () => {
    expect(resetPasswordErrors("Tawkeel2026", "Tawkeel2026")).toEqual({});
  });

  it("uses the sign-up rule: at least 8, letters and digits", () => {
    expect(resetPasswordErrors("Ab1", "Ab1").password).toBeDefined();
    expect(resetPasswordErrors("abcdefgh", "abcdefgh").password).toBeDefined();
    expect(resetPasswordErrors("", "").password).toBeDefined();
  });

  it("refuses more than the API's 128 characters", () => {
    const long = "a1".repeat(PASSWORD_MAX / 2) + "b";
    expect(resetPasswordErrors(long, long).password).toContain("128");
  });

  it("requires a matching confirmation", () => {
    expect(resetPasswordErrors("Tawkeel2026", "").confirm).toBeDefined();
    expect(resetPasswordErrors("Tawkeel2026", "Tawkeel2027").confirm).toBeDefined();
  });
});
