/**
 * Weekly time slots (SCRUM-379, backend SCRUM-378): a weekday plus a local
 * start/end time, used for a lawyer's weekly hours and a client's preferred
 * times. The same shape and rules as the API (services/availability/slots.py):
 *
 * - `weekday`: 0 = Monday ... 6 = Sunday (Python's `date.weekday()`);
 * - `start` / `end`: "HH:MM" wall-clock times in Cairo (never converted);
 * - on a 15-minute grid, start before end, no two slots on one day overlap
 *   (touching is fine), at most 50 slots.
 */

import { formatTime } from "@/lib/format";

export interface WeeklySlot {
  weekday: number;
  start: string;
  end: string;
}

export const TIMEZONE = "Africa/Cairo";
export const MAX_SLOTS = 50;
export const GRANULARITY_MINUTES = 15;

/** Days in the order Egyptians read a week: Saturday first. */
export const WEEKDAYS: { weekday: number; label: string }[] = [
  { weekday: 5, label: "السبت" },
  { weekday: 6, label: "الأحد" },
  { weekday: 0, label: "الإثنين" },
  { weekday: 1, label: "الثلاثاء" },
  { weekday: 2, label: "الأربعاء" },
  { weekday: 3, label: "الخميس" },
  { weekday: 4, label: "الجمعة" },
];

export const WEEKDAY_LABEL: Record<number, string> = Object.fromEntries(
  WEEKDAYS.map((d) => [d.weekday, d.label]),
);

export function toMinutes(hhmm: string): number {
  const [h, m] = hhmm.split(":").map(Number);
  return h * 60 + m;
}

function fromMinutes(total: number): string {
  const h = Math.floor(total / 60);
  const m = total % 60;
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}`;
}

/** Every time on the grid, "00:00" ... "23:45". */
export const TIME_OPTIONS: string[] = Array.from({ length: (24 * 60) / GRANULARITY_MINUTES }, (_, i) =>
  fromMinutes(i * GRANULARITY_MINUTES),
);

/** "10:00" -> "10:00 ص" in the app's locale. */
export function timeLabel(hhmm: string): string {
  const [h, m] = hhmm.split(":").map(Number);
  return formatTime(new Date(2000, 0, 1, h, m));
}

/** Slots sorted by day (Saturday first) then start time. */
export function sortSlots(slots: WeeklySlot[]): WeeklySlot[] {
  const order = (weekday: number) => WEEKDAYS.findIndex((d) => d.weekday === weekday);
  return [...slots].sort((a, b) => order(a.weekday) - order(b.weekday) || toMinutes(a.start) - toMinutes(b.start));
}

export function sameSlots(a: WeeklySlot[], b: WeeklySlot[]): boolean {
  const key = (s: WeeklySlot) => `${s.weekday}|${s.start}|${s.end}`;
  const x = sortSlots(a).map(key);
  const y = sortSlots(b).map(key);
  return x.length === y.length && x.every((k, i) => k === y[i]);
}

/**
 * A new slot for `weekday`, up to 4 hours long: 10:00-14:00 on an empty day,
 * else right after the day's last slot, else the first free gap of the day.
 * Null only when the day has no free 15 minutes left.
 */
export function nextSlot(slots: WeeklySlot[], weekday: number): WeeklySlot | null {
  const dayEnd = 24 * 60 - GRANULARITY_MINUTES; // the last time on the grid
  const taken = slots
    .filter((s) => s.weekday === weekday)
    .map((s) => [toMinutes(s.start), toMinutes(s.end)] as const)
    .sort((a, b) => a[0] - b[0]);
  if (taken.length === 0) return { weekday, start: "10:00", end: "14:00" };
  const make = (start: number, limit: number) => ({
    weekday,
    start: fromMinutes(start),
    end: fromMinutes(Math.min(start + 4 * 60, limit)),
  });
  const lastEnd = Math.max(...taken.map(([, end]) => end));
  if (dayEnd - lastEnd >= GRANULARITY_MINUTES) return make(lastEnd, dayEnd);
  let free = 0;
  for (const [start, end] of taken) {
    if (start - free >= GRANULARITY_MINUTES) return make(free, start);
    free = Math.max(free, end);
  }
  return null;
}

/**
 * Problems per weekday (Arabic, for the screen) and for the whole set. Empty
 * when the API would accept the set.
 */
export function slotErrors(slots: WeeklySlot[]): { byDay: Record<number, string>; total: string | null } {
  const byDay: Record<number, string> = {};
  const offGrid = (t: string) => !TIME_OPTIONS.includes(t);
  for (const { weekday } of WEEKDAYS) {
    const day = slots
      .filter((s) => s.weekday === weekday)
      .sort((a, b) => toMinutes(a.start) - toMinutes(b.start));
    for (const [i, s] of day.entries()) {
      // The pickers only offer grid times; this guards stored or mock data.
      if (offGrid(s.start) || offGrid(s.end)) {
        byDay[weekday] = `اختر أوقاتاً كل ${GRANULARITY_MINUTES} دقيقة.`;
        break;
      }
      if (toMinutes(s.start) >= toMinutes(s.end)) {
        byDay[weekday] = "وقت النهاية يجب أن يكون بعد وقت البداية.";
        break;
      }
      if (i > 0 && toMinutes(s.start) < toMinutes(day[i - 1].end)) {
        byDay[weekday] = "فترتان في نفس اليوم متداخلتان.";
        break;
      }
    }
  }
  const badDay = slots.some((s) => !(s.weekday in WEEKDAY_LABEL));
  const total =
    slots.length > MAX_SLOTS
      ? `يمكنك إضافة ${MAX_SLOTS} فترة على الأكثر.`
      : badDay
        ? "يوم غير معروف في الأوقات."
        : null;
  return { byDay, total };
}

/** "السبت 10:00 ص – 2:00 م" for read-only lists. */
export function slotText(s: WeeklySlot): string {
  return `${WEEKDAY_LABEL[s.weekday] ?? ""} ${timeLabel(s.start)} – ${timeLabel(s.end)}`;
}
