/**
 * The "why suggested" line under each matched lawyer (SCRUM-611, practice
 * mode). A copy of the backend's `services/matching/explanation.py`
 * (SCRUM-353): change both together.
 *
 * A fixed Arabic template filled from the lawyer's own profile fields and the
 * match flags; no client text. A missing field is left out, never guessed.
 * The wording fits any lawyer, man or woman.
 */

import { NICHE_LABELS } from "@/lib/intake/fields";
import type { Match } from "./rules";

export const FALLBACK_AR = "حساب موثَّق على المنصة";
const SEP = "، ";

/** Arabic number agreement: 1 سنة واحدة, 2 سنتين, 3-10 سنوات, 11+ سنة. */
export function yearsText(years: number | null): string | null {
  if (!years || years < 1) return null;
  if (years === 1) return "خبرة سنة واحدة";
  if (years === 2) return "خبرة سنتين";
  if (years <= 10) return `خبرة ${years} سنوات`;
  return `خبرة ${years} سنة`;
}

function fees(match: Match): string | null {
  const { feeMin: low, feeMax: high } = match.candidate;
  let text: string;
  if (low !== null && high !== null) text = `الأتعاب ${low}–${high} ج.م`;
  else if (low !== null) text = `الأتعاب من ${low} ج.م`;
  else if (high !== null) text = `الأتعاب حتى ${high} ج.م`;
  else return null;
  if (match.nearest) return `${text} (الأقرب لميزانيتك)`;
  if (match.withinBudget) return `${text} وتبدأ في حدود ميزانيتك`; // the lowest fee fits
  return text;
}

function rating(value: number | null): string | null {
  if (value === null) return null;
  return `التقييم ${value.toFixed(1).replace(/\.0$/, "")} من 5`;
}

/** One line, parts joined by "، ", in a fixed order. */
export function explain(match: Match, niche: string | null): string {
  const label = niche && niche !== "unsure" ? NICHE_LABELS[niche] : undefined;
  const parts = [
    match.nicheMatch && label ? `تخصص ${label}` : null,
    fees(match),
    yearsText(match.candidate.yearsExperience),
    rating(match.candidate.rating),
    match.candidate.city ? `في ${match.candidate.city}` : null,
  ];
  return parts.filter(Boolean).join(SEP) || FALLBACK_AR;
}
