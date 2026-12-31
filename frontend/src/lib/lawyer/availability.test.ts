/** SCRUM-381: time off over a booked meeting is refused, and the lawyer is told why. */
import { afterEach, expect, it, vi } from "vitest";

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.resetModules();
});

it("says that a booked meeting is in the way", async () => {
  vi.stubEnv("NEXT_PUBLIC_API_URL", "http://api.test");
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({ detail: { code: "block_overlaps_meetings" } }, { status: 409 })),
  );
  vi.resetModules();
  const { addTimeOff, availabilityErrorCopy } = await import("./availability");

  await expect(addTimeOff("2027-01-11T08:00:00Z", "2027-01-11T09:00:00Z", null, "t")).rejects.toMatchObject({
    code: "meeting_booked",
  });
  expect(availabilityErrorCopy.meeting_booked).toContain("موعد محجوز");
});
