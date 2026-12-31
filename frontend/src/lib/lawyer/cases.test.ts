import { afterEach, describe, expect, it, vi } from "vitest";

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

async function errorOf(status: number, action: "read" | "save") {
  vi.stubEnv("NEXT_PUBLIC_API_URL", "http://api.test");
  vi.resetModules();
  const { getLawyerCase, saveCaseNotes } = await import("./cases");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: "x" }), { status })));
  const call = action === "read" ? getLawyerCase("c1", "t") : saveCaseNotes("c1", "ملاحظة", "t");
  return call.then(() => null, (err) => err.code);
}

describe("a case that can't be read or saved (SCRUM-560)", () => {
  it("only a 404 means the case is gone while saving", async () => {
    expect(await errorOf(404, "save")).toBe("not_found");
    expect(await errorOf(403, "save")).toBe("unknown");
  });

  it("another lawyer's case looks like a missing one", async () => {
    expect(await errorOf(403, "read")).toBe("not_found");
  });
});
