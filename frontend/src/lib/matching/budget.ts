/**
 * Read the client's budget from the intake's free text (SCRUM-611, practice
 * mode). A copy of the backend's `services/matching/budget.py` (SCRUM-352):
 * change both together.
 *
 * Digits only, Arabic or Western, with "ألف/آلاف" as x1000. A lone "ألف" (or
 * "لألف") is 1000, so "من ٥٠٠ إلى ألف" reads as 1000. A range counts as its
 * top end. Number words ("ألفين", "خمسمية") are not guessed: no number means
 * no budget filter. When some numbers are marked as money (a currency or
 * "ألف" right after them), only those count, so a year in the same text is
 * not read as the budget ("500 جنيه قبل 2027" -> 500).
 */

const ARABIC_DIGITS = "٠١٢٣٤٥٦٧٨٩";
const PERSIAN_DIGITS = "۰۱۲۳۴۵۶۷۸۹";

// A letter, digit or underscore: Python's `\w` on text.
const WORD = String.raw`[\p{L}\p{N}_]`;
const END = `(?!${WORD})`; // the word ends here: "ك" in "كل" is not "thousand"

// "3,000" / "٣٬٥٠٠" / "5.000": a separator between a digit and exactly three
// digits. ("1.5 ألف" keeps its decimal point: one digit follows.)
const THOUSANDS_SEP = /(?<=\d)[,٬.](?=\d{3}(?!\d))/g;
const AMOUNT = new RegExp(
  String.raw`(\d+(?:[.٫]\d+)?)\s*` +
    `(?:(ألف|الف|آلاف|الاف|ألاف|الآف|ألوف|ك|k)${END})?\\s*` +
    String.raw`(?:(جنيهات|جنيه|جنية|ج\.\s?م|ج|egp|le)` +
    `${END})?`,
  "giu",
);
// "ألف" with no number before it: one thousand ("إلى ألف", "لألف").
const BARE_THOUSAND = new RegExp(`(?<!${WORD})ل?(?:ألف|الف)${END}`, "gu");

// Below this it is a count or a date ("2 جلسات"), not money in EGP; above
// this it is a phone or case number.
export const MIN_AMOUNT = 50;
export const MAX_AMOUNT = 10_000_000;
const MAX_TEXT = 500;

function toAsciiDigits(text: string): string {
  return text.replace(/[٠-٩۰-۹]/g, (d) => {
    const i = ARABIC_DIGITS.indexOf(d);
    return String(i >= 0 ? i : PERSIAN_DIGITS.indexOf(d));
  });
}

/** The most the client can pay, in EGP, or null when no amount is written. */
export function parseBudget(text: string | null | undefined): number | null {
  if (!text) return null;
  // Python slices code points, not UTF-16 units.
  const clean = toAsciiDigits(Array.from(text).slice(0, MAX_TEXT).join("")).replace(THOUSANDS_SEP, "");
  const plain: number[] = [];
  const money: number[] = [];
  const taken: [number, number][] = [];
  for (const match of clean.matchAll(AMOUNT)) {
    const [whole, number, thousands, currency] = match;
    const start = match.index ?? 0;
    taken.push([start, start + whole.length]);
    let value = Number(number.replace("٫", "."));
    if (thousands) value *= 1000;
    if (value < MIN_AMOUNT || value > MAX_AMOUNT) continue;
    (thousands || currency ? money : plain).push(Math.trunc(value));
  }
  for (const match of clean.matchAll(BARE_THOUSAND)) {
    const at = match.index ?? 0;
    if (!taken.some(([a, b]) => a <= at && at < b)) money.push(1000); // not "5 ألف"
  }
  const amounts = money.length > 0 ? money : plain;
  return amounts.length > 0 ? Math.max(...amounts) : null;
}
