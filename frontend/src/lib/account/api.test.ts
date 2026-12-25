/** SCRUM-566: how the account settings screen talks to the API. */
import { describe, expect, it } from "vitest";
import {
  AccountApiError,
  DELETE_CONFIRM,
  accountErrorMessage,
  fromConsents,
  fromToken,
  toAccountBody,
  toAccountError,
} from "./api";

function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

describe("toAccountBody (PATCH /me/account sends only what changed)", () => {
  it("sends nothing when nothing changed", () => {
    expect(toAccountBody({})).toEqual({});
  });

  it("sends only the name when only the name changed", () => {
    expect(toAccountBody({ fullName: "منى علي" })).toEqual({ full_name: "منى علي" });
  });

  it("an empty or blank phone clears it (null)", () => {
    expect(toAccountBody({ phone: "" })).toEqual({ phone: null });
    expect(toAccountBody({ phone: "   " })).toEqual({ phone: null });
    expect(toAccountBody({ phone: null })).toEqual({ phone: null });
  });

  it("never sends email: the API can't change it yet", () => {
    const body = toAccountBody({ fullName: "منى علي", phone: "01012345678" });
    expect(Object.keys(body).sort()).toEqual(["full_name", "phone"]);
  });
});

describe("toAccountError (error statuses map to what the screen shows)", () => {
  it("401: session ended", async () => {
    expect((await toAccountError(json(401, { detail: "x" }))).code).toBe("unauthorized");
  });

  it("403 consent_required is not a wrong password", async () => {
    const res = json(403, { detail: { code: "consent_required", missing: ["terms"] } });
    expect((await toAccountError(res)).code).toBe("consent_required");
  });

  it("403 from the password check: wrong password (string or coded detail)", async () => {
    expect((await toAccountError(json(403, { detail: "Wrong password" }))).code).toBe("wrong_password");
    const coded = json(403, { detail: { code: "wrong_password", message: "Wrong password" } });
    expect((await toAccountError(coded)).code).toBe("wrong_password");
  });

  it("403 for any other reason is not shown as a wrong password", async () => {
    expect((await toAccountError(json(403, { detail: "Not enough permissions" }))).code).toBe("unknown");
    expect((await toAccountError(json(403, { detail: { code: "forbidden" } }))).code).toBe("unknown");
  });

  it("409: account that can't be deleted (admin, lawyer with open cases)", async () => {
    expect((await toAccountError(json(409, { detail: { code: "open_cases", message: "x" } }))).code).toBe(
      "cannot_delete",
    );
    expect((await toAccountError(json(409, { detail: { code: "admin_not_deletable" } }))).code).toBe(
      "cannot_delete",
    );
  });

  it("409 verification_locked on a name change is not a deletion refusal", async () => {
    const res = json(409, { detail: { code: "verification_locked", fields: ["full_name"] } });
    expect((await toAccountError(res)).code).toBe("name_locked");
  });

  it("422 same_password vs any other 422", async () => {
    expect((await toAccountError(json(422, { detail: { code: "same_password" } }))).code).toBe("same_password");
    expect((await toAccountError(json(422, { detail: [{ loc: ["body", "phone"] }] }))).code).toBe("invalid");
  });

  it("429 keeps Retry-After and says how long to wait", async () => {
    const err = await toAccountError(json(429, { detail: { code: "rate_limited" } }, { "Retry-After": "300" }));
    expect(err.code).toBe("rate_limited");
    expect(err.retryAfter).toBe(300);
    expect(accountErrorMessage(err)).toContain("5 دقيقة");
  });

  it("429 without Retry-After: the plain message", async () => {
    const err = await toAccountError(json(429, { detail: "x" }));
    expect(err.retryAfter).toBeNull();
    expect(accountErrorMessage(err)).toBe(accountErrorMessage(new AccountApiError("rate_limited")));
  });

  it("anything else: unknown", async () => {
    expect((await toAccountError(new Response("oops", { status: 500 }))).code).toBe("unknown");
  });
});

describe("fromToken (a password change replaces the session token)", () => {
  it("uses the new token and its expiry", () => {
    expect(fromToken({ access_token: "new.jwt", expires_in: 3600 }, 1_000)).toEqual({
      token: "new.jwt",
      expiresAt: 1_000 + 3_600_000,
    });
  });
});

describe("fromConsents (consent history)", () => {
  it("newest first, share_summary keeps its request", () => {
    const list = fromConsents([
      { id: "a", type: "terms", version: "v1", accepted_at: "2026-10-01T09:00:00Z", request_id: null },
      { id: "b", type: "share_summary", version: "s1", accepted_at: "2026-11-20T10:00:00Z", request_id: "r1" },
      { id: "c", type: "privacy", version: "p1", accepted_at: "2026-10-01T09:00:01Z", request_id: null },
    ]);
    expect(list.map((c) => c.id)).toEqual(["b", "c", "a"]);
    expect(list[0]).toMatchObject({ type: "share_summary", requestId: "r1", acceptedAt: "2026-11-20T10:00:00Z" });
  });
});

describe("delete my data", () => {
  it("sends the confirm word the API expects", () => {
    expect(DELETE_CONFIRM).toBe("DELETE");
  });
});
