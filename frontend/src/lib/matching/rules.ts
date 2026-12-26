/**
 * The lawyer matching rules (SCRUM-611, practice mode; PRD C7, story
 * SCRUM-255). A copy of the backend's `services/matching/rules.py`
 * (SCRUM-352): change both together. With a backend, the screen shows the
 * server's answer and never runs these.
 *
 * 1. Niche: only lawyers who list the intake's niche. No niche (or "unsure"):
 *    nobody is filtered out, and the list says so.
 * 2. Budget: a lawyer fits when their lowest fee is within the budget. No
 *    readable budget -> no filter, with a note. Nobody fits -> the
 *    `NEAREST_COUNT` lawyers whose lowest fee is closest, with a note. Nobody
 *    has a fee at all -> those lawyers, with a different note.
 * 3. Order: rating (highest first, unrated last), then the next free weekly
 *    slot (soonest first, no slots last; time off is skipped), then the id.
 *    Nearest matches are ordered by how close their fee is first.
 *
 * Nothing else (experience, city, fees, sign-up date) moves a lawyer up:
 * there is no paid placement.
 */

import { TIMEZONE, toMinutes, type WeeklySlot } from "@/lib/availability/slots";

export const NEAREST_COUNT = 3;
/** How far ahead to look for a free slot; blocks are at most a year ahead. */
export const HORIZON_DAYS = 372;
const UNSURE = "unsure";

export const RANKING_RULE_AR =
  "نعرض المحامين المتخصصين في نوع قضيتك وفي حدود ميزانيتك. الترتيب حسب " +
  "التقييم أولًا، ثم أقرب موعد متاح. لا يوجد ترتيب مدفوع.";

export type MatchNoteCode = "niche_unknown" | "no_niche_match" | "budget_unknown" | "no_budget_fit" | "no_fee_info";

export const NOTES_AR: Record<MatchNoteCode, string> = {
  niche_unknown: "نوع القضية غير محدد، فنعرض المحامين في كل التخصصات.",
  no_niche_match: "لا يوجد حاليًا محامٍ متاح في هذا التخصص.",
  budget_unknown: "لم نقرأ مبلغًا محددًا في ميزانيتك، فلم نستبعد أحدًا بسبب الأتعاب.",
  no_budget_fit: "لا يوجد محامٍ في حدود ميزانيتك، فنعرض الأقرب لها.",
  no_fee_info: "لم يحدد المحامون في هذا التخصص أتعابهم بعد، فنعرضهم دون مقارنة بميزانيتك.",
};

/** A verified lawyer's profile fields the rules may use. */
export interface Candidate {
  id: string;
  niches: string[];
  feeMin: number | null;
  feeMax: number | null;
  yearsExperience: number | null;
  city: string | null;
  rating: number | null;
  slots: WeeklySlot[];
  /** Time off as [start, end] instants. */
  blocks?: [Date, Date][];
}

export interface Criteria {
  niche: string | null;
  budgetMax: number | null;
}

export interface Match<C extends Candidate = Candidate> {
  candidate: C;
  /** True only when a known niche was matched. */
  nicheMatch: boolean;
  /** Null: no budget to compare with. */
  withinBudget: boolean | null;
  /** Shown only because nobody fit the budget. */
  nearest: boolean;
  nextSlotMinutes: number | null;
}

export interface MatchResult<C extends Candidate = Candidate> {
  matches: Match<C>[];
  notes: MatchNoteCode[];
}

export function lowestFee(c: Candidate): number | null {
  return c.feeMin ?? c.feeMax;
}

// --- Cairo wall-clock time ------------------------------------------------------

const cairoFormat = new Intl.DateTimeFormat("en-US", {
  timeZone: TIMEZONE,
  hourCycle: "h23",
  year: "numeric",
  month: "numeric",
  day: "numeric",
  hour: "numeric",
  minute: "numeric",
  second: "numeric",
});

/** The Cairo wall-clock fields of an instant. */
function cairoFields(ms: number) {
  const parts = Object.fromEntries(cairoFormat.formatToParts(ms).map((p) => [p.type, Number(p.value)]));
  return { year: parts.year, month: parts.month, day: parts.day, hour: parts.hour, minute: parts.minute, second: parts.second };
}

function cairoOffset(ms: number): number {
  const f = cairoFields(ms);
  return Date.UTC(f.year, f.month - 1, f.day, f.hour, f.minute, f.second) - Math.floor(ms / 1000) * 1000;
}

const DAY_MS = 24 * 60 * 60 * 1000;

/**
 * The instant of a Cairo wall-clock time (`month` 1-12, `minutes` past
 * midnight), as Python's `datetime.combine(..., tzinfo=cairo)` (fold=0) does:
 * in the hour that repeats when summer time ends, the earlier instant; in the
 * hour skipped when it starts, the offset from before the change.
 */
function cairoInstant(year: number, month: number, day: number, minutes: number): number {
  const asUtc = Date.UTC(year, month - 1, day, 0, minutes);
  const before = asUtc - cairoOffset(asUtc - DAY_MS);
  const after = asUtc - cairoOffset(asUtc + DAY_MS);
  const real = [before, after].filter((t) => {
    const f = cairoFields(t);
    return Date.UTC(f.year, f.month - 1, f.day, f.hour, f.minute) === asUtc;
  });
  return real.length > 0 ? Math.min(...real) : before;
}

/**
 * Minutes from `now` to the first free moment in a weekly slot (0 if `now` is
 * inside one), skipping time off. Slots are Cairo wall-clock times. Null
 * without slots, or if time off covers every slot in the next `HORIZON_DAYS`.
 */
export function nextFreeSlotMinutes(slots: WeeklySlot[], now: Date, blocks: [Date, Date][] = []): number | null {
  const byDay = new Map<number, WeeklySlot[]>();
  for (const slot of [...slots].sort((a, b) => a.weekday - b.weekday || toMinutes(a.start) - toMinutes(b.start))) {
    byDay.set(slot.weekday, [...(byDay.get(slot.weekday) ?? []), slot]);
  }
  if (byDay.size === 0) return null;
  const nowMs = now.getTime();
  const off = blocks.map(([a, b]) => [a.getTime(), b.getTime()] as const).sort((x, y) => x[0] - y[0] || x[1] - y[1]);
  const today = cairoFields(nowMs);
  for (let offset = 0; offset < HORIZON_DAYS; offset++) {
    const date = new Date(Date.UTC(today.year, today.month - 1, today.day + offset));
    const [y, m, d] = [date.getUTCFullYear(), date.getUTCMonth() + 1, date.getUTCDate()];
    const weekday = (date.getUTCDay() + 6) % 7; // 0 = Monday
    for (const slot of byDay.get(weekday) ?? []) {
      let free = Math.max(nowMs, cairoInstant(y, m, d, toMinutes(slot.start)));
      const slotEnd = cairoInstant(y, m, d, toMinutes(slot.end));
      for (const [offStart, offEnd] of off) {
        // sorted: push past each block in turn
        if (offStart <= free && free < offEnd) free = offEnd;
      }
      if (free < slotEnd) return Math.floor((free - nowMs) / 60000);
    }
  }
  return null;
}

// --- Matching -------------------------------------------------------------------

function compareRank(a: Match, b: Match): number {
  const ra = a.candidate.rating;
  const rb = b.candidate.rating;
  const sa = a.nextSlotMinutes;
  const sb = b.nextSlotMinutes;
  return (
    Number(ra === null) - Number(rb === null) ||
    (rb ?? 0) - (ra ?? 0) ||
    Number(sa === null) - Number(sb === null) ||
    (sa ?? 0) - (sb ?? 0) ||
    (a.candidate.id < b.candidate.id ? -1 : a.candidate.id > b.candidate.id ? 1 : 0)
  );
}

export function matchLawyers<C extends Candidate>(candidates: C[], criteria: Criteria, now: Date): MatchResult<C> {
  const notes: MatchNoteCode[] = [];
  const niche = criteria.niche;
  const knownNiche = niche !== null && niche !== "" && niche !== UNSURE;
  let pool: C[];
  if (knownNiche) {
    pool = candidates.filter((c) => c.niches.includes(niche));
    if (pool.length === 0) return { matches: [], notes: ["no_niche_match"] };
  } else {
    pool = [...candidates];
    notes.push("niche_unknown");
  }

  const make = (c: C, withinBudget: boolean | null, nearest = false): Match<C> => ({
    candidate: c,
    nicheMatch: knownNiche,
    withinBudget,
    nearest,
    nextSlotMinutes: nextFreeSlotMinutes(c.slots, now, c.blocks ?? []),
  });
  const ranked = (matches: Match<C>[]) => matches.sort(compareRank);

  const budget = criteria.budgetMax;
  if (budget === null) {
    notes.push("budget_unknown");
    return { matches: ranked(pool.map((c) => make(c, null))), notes };
  }

  const fitting = pool.filter((c) => {
    const fee = lowestFee(c);
    return fee !== null && fee <= budget;
  });
  if (fitting.length > 0) return { matches: ranked(fitting.map((c) => make(c, true))), notes };

  const priced = pool.filter((c) => lowestFee(c) !== null).map((c) => make(c, false, true));
  if (priced.length === 0) {
    // nobody in the pool has set fees: show them, unjudged
    notes.push("no_fee_info");
    return { matches: ranked(pool.map((c) => make(c, null))), notes };
  }
  priced.sort(
    (a, b) => (lowestFee(a.candidate) as number) - (lowestFee(b.candidate) as number) || compareRank(a, b),
  );
  notes.push("no_budget_fit");
  return { matches: priced.slice(0, NEAREST_COUNT), notes };
}
