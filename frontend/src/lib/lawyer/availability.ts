/**
 * The signed-in lawyer's availability (SCRUM-379, backend SCRUM-378, PRD L3).
 *
 * With NEXT_PUBLIC_API_URL set:
 *
 *   GET    {API}/lawyer/availability             -> { timezone, slots, blocks }
 *   PUT    {API}/lawyer/availability/slots       { slots } -> same; replaces the whole week
 *     422 -> a slot the server refuses (the old week is kept)
 *   POST   {API}/lawyer/availability/blocks      { start_at, end_at, reason } -> the block (201)
 *   DELETE {API}/lawyer/availability/blocks/{id} -> 204
 *
 * Weekly slots are Cairo wall-clock times. Time off ("blocks") is a pair of
 * instants: the lawyer picks Cairo times and they are sent with Cairo's offset
 * for that date, so the browser's own time zone never matters. Reasons are
 * the lawyer's own notes; clients never see them.
 *
 * Without a backend (practice mode) everything lives in memory only.
 */

import { noticeConsentRequired } from "@/lib/legal/api";
import { TIMEZONE, type WeeklySlot } from "@/lib/availability/slots";

export interface TimeOff {
  id: string;
  /** ISO instants (UTC). */
  startAt: string;
  endAt: string;
  reason: string | null;
}

export interface Availability {
  slots: WeeklySlot[];
  blocks: TimeOff[];
}

export const BLOCK_REASON_MAX = 200;

export type AvailabilityErrorCode =
  | "unauthorized"
  | "no_profile"
  | "invalid"
  | "not_found"
  | "meeting_booked"
  | "consent_required"
  | "network"
  | "unknown";

export class AvailabilityApiError extends Error {
  constructor(public code: AvailabilityErrorCode) {
    super(code);
  }
}

export const availabilityErrorCopy: Record<AvailabilityErrorCode, string> = {
  unauthorized: "انتهت جلستك. يرجى تسجيل الدخول مرة أخرى.",
  no_profile: "لا يوجد ملف محامٍ مرتبط بحسابك. تواصل مع فريق توكيل.",
  invalid: "لم يقبل الخادم بعض الأوقات. راجعها ثم أعد الحفظ.",
  not_found: "لم يعد هذا الوقت موجوداً. حدّث الصفحة.",
  meeting_booked: "لديك موعد محجوز في هذا الوقت. ألغِ الموعد أولاً.",
  consent_required: "يجب الموافقة على الشروط المحدّثة أولاً. بعد الموافقة، أعد المحاولة.",
  network: "تعذّر الاتصال بالخادم. تحقّق من اتصالك بالإنترنت ثم أعد المحاولة.",
  unknown: "حدث خطأ غير متوقع. يرجى المحاولة مرة أخرى.",
};

/** Cairo's UTC offset in minutes (120 or 180) at this instant. */
function cairoOffsetMinutes(instant: Date): number {
  try {
    const part = new Intl.DateTimeFormat("en-US", { timeZone: TIMEZONE, timeZoneName: "longOffset" })
      .formatToParts(instant)
      .find((p) => p.type === "timeZoneName")?.value;
    const match = part?.match(/GMT([+-])(\d{2}):?(\d{2})?/);
    if (match) return (match[1] === "-" ? -1 : 1) * (Number(match[2]) * 60 + Number(match[3] ?? 0));
  } catch {
    // Older browsers without "longOffset": work it out from the wall clock.
    const wall = isoToCairoLocal(instant.toISOString());
    const [date, time] = wall.split("T");
    const [y, m, d] = date.split("-").map(Number);
    const [h, mi] = time.split(":").map(Number);
    return Math.round((Date.UTC(y, m - 1, d, h, mi) - instant.getTime()) / 60000 / 15) * 15;
  }
  return 120;
}

/** "2026-12-20T09:00" (Cairo wall time, from <input type="datetime-local">) -> ISO with offset. */
export function cairoLocalToIso(local: string): string {
  const [date, time] = local.split("T");
  const [y, m, d] = date.split("-").map(Number);
  const [h, mi] = time.split(":").map(Number);
  const wallAsUtc = Date.UTC(y, m - 1, d, h, mi);
  // Guess the instant with standard time (+02:00), then correct it once with
  // the offset in force at that instant. Right on both sides of a clock
  // change; a wall time that is skipped or repeated gets one valid reading.
  let offset = cairoOffsetMinutes(new Date(wallAsUtc - 120 * 60000));
  offset = cairoOffsetMinutes(new Date(wallAsUtc - offset * 60000));
  const sign = offset < 0 ? "-" : "+";
  const abs = Math.abs(offset);
  const hhmm = `${String(Math.floor(abs / 60)).padStart(2, "0")}:${String(abs % 60).padStart(2, "0")}`;
  return `${date}T${String(h).padStart(2, "0")}:${String(mi).padStart(2, "0")}:00${sign}${hhmm}`;
}

/** An ISO instant -> "YYYY-MM-DDTHH:MM" in Cairo time (for the inputs' min). */
export function isoToCairoLocal(iso: string): string {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("en-CA", {
      timeZone: TIMEZONE,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    })
      .formatToParts(new Date(iso))
      .map((p) => [p.type, p.value]),
  );
  return `${parts.year}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}`;
}

// --- real API ------------------------------------------------------------------

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

interface AvailabilityResponse {
  timezone: string;
  slots: { id: string; weekday: number; start: string; end: string }[];
  blocks: BlockResponse[];
}

interface BlockResponse {
  id: string;
  start_at: string;
  end_at: string;
  reason: string | null;
}

const fromBlock = (b: BlockResponse): TimeOff => ({ id: b.id, startAt: b.start_at, endAt: b.end_at, reason: b.reason });

function fromResponse(data: AvailabilityResponse): Availability {
  return {
    slots: data.slots.map(({ weekday, start, end }) => ({ weekday, start, end })),
    blocks: data.blocks.map(fromBlock),
  };
}

async function call(
  path: string,
  token: string | null,
  init: { method: "GET" | "PUT" | "POST" | "DELETE"; body?: unknown },
): Promise<Response> {
  let res: Response;
  try {
    res = await fetch(API_URL + path, {
      method: init.method,
      headers: { "Content-Type": "application/json", ...(token ? { Authorization: `Bearer ${token}` } : {}) },
      ...(init.body === undefined ? {} : { body: JSON.stringify(init.body) }),
    });
  } catch {
    throw new AvailabilityApiError("network");
  }
  if (!res.ok) {
    if (await noticeConsentRequired(res)) throw new AvailabilityApiError("consent_required");
    // Deleting one time-off item: missing or someone else's (403) both mean
    // "not yours to delete", shown as already gone.
    const oneBlock = init.method === "DELETE" && path.includes("/blocks/");
    const codes: Record<number, AvailabilityErrorCode> = {
      401: "unauthorized",
      403: oneBlock ? "not_found" : "unknown",
      404: oneBlock ? "not_found" : "no_profile",
      409: "meeting_booked", // time off over a booked meeting (SCRUM-381)
      422: "invalid",
    };
    throw new AvailabilityApiError(codes[res.status] ?? "unknown");
  }
  return res;
}

const real = {
  async get(token: string | null) {
    const res = await call("/lawyer/availability", token, { method: "GET" });
    return fromResponse((await res.json()) as AvailabilityResponse);
  },
  async replaceSlots(slots: WeeklySlot[], token: string | null) {
    const res = await call("/lawyer/availability/slots", token, { method: "PUT", body: { slots } });
    return fromResponse((await res.json()) as AvailabilityResponse);
  },
  async addBlock(startAt: string, endAt: string, reason: string | null, token: string | null) {
    const res = await call("/lawyer/availability/blocks", token, {
      method: "POST",
      body: { start_at: startAt, end_at: endAt, reason },
    });
    return fromBlock((await res.json()) as BlockResponse);
  },
  async deleteBlock(id: string, token: string | null) {
    await call(`/lawyer/availability/blocks/${encodeURIComponent(id)}`, token, { method: "DELETE" });
  },
};

// --- practice mode -------------------------------------------------------------

const delay = () => new Promise((r) => setTimeout(r, 300));

let practice: Availability = {
  slots: [
    { weekday: 6, start: "10:00", end: "14:00" },
    { weekday: 1, start: "16:00", end: "20:00" },
  ],
  blocks: [],
};

const copy = (a: Availability): Availability => ({ slots: a.slots.map((s) => ({ ...s })), blocks: [...a.blocks] });

const mock = {
  async get() {
    await delay();
    return copy(practice);
  },
  async replaceSlots(slots: WeeklySlot[]) {
    await delay();
    practice = { ...practice, slots: slots.map((s) => ({ ...s })) };
    return copy(practice);
  },
  async addBlock(startAt: string, endAt: string, reason: string | null) {
    await delay();
    if (new Date(endAt) <= new Date(startAt)) throw new AvailabilityApiError("invalid");
    const block: TimeOff = {
      id: crypto.randomUUID(),
      startAt: new Date(startAt).toISOString(),
      endAt: new Date(endAt).toISOString(),
      reason,
    };
    practice = { ...practice, blocks: [...practice.blocks, block] };
    return block;
  },
  async deleteBlock(id: string) {
    await delay();
    if (!practice.blocks.some((b) => b.id === id)) throw new AvailabilityApiError("not_found");
    practice = { ...practice, blocks: practice.blocks.filter((b) => b.id !== id) };
  },
};

// --- public API ----------------------------------------------------------------

export function getAvailability(token: string | null): Promise<Availability> {
  return API_URL ? real.get(token) : mock.get();
}

/** Replace the whole weekly set; returns what is now stored. */
export function replaceWeeklySlots(slots: WeeklySlot[], token: string | null): Promise<Availability> {
  return API_URL ? real.replaceSlots(slots, token) : mock.replaceSlots(slots);
}

/** `startAt` / `endAt` are ISO instants with an offset (see `cairoLocalToIso`). */
export function addTimeOff(startAt: string, endAt: string, reason: string | null, token: string | null): Promise<TimeOff> {
  return API_URL ? real.addBlock(startAt, endAt, reason, token) : mock.addBlock(startAt, endAt, reason);
}

export function deleteTimeOff(id: string, token: string | null): Promise<void> {
  return API_URL ? real.deleteBlock(id, token) : mock.deleteBlock(id);
}
