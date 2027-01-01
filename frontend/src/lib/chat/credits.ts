/**
 * The free-question counter (SCRUM-543; backend SCRUM-542, docs/credits.md).
 *
 *   GET {API}/credits -> { balance, monthly_allowance, resets_at, unlimited }
 *
 * Accounts only: a guest's balance is known from their first question on
 * (`credits_remaining` in the chat stream). The server enforces the quota;
 * these numbers are only shown.
 */
import { LOCALE, formatDate, formatNumber } from "@/lib/format";
import { ChatApiError } from "./api";

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

export interface Credits {
  balance: number;
  /** When an account's free questions renew; null for guests. */
  resetsAt: string | null;
}

interface CreditsResponse {
  balance: number | null;
  monthly_allowance: number | null;
  resets_at: string | null;
  unlimited: boolean;
}

/** Null when unlimited: nothing to count. */
export function toCredits(data: CreditsResponse): Credits | null {
  if (data.unlimited || typeof data.balance !== "number") return null;
  return { balance: data.balance, resetsAt: data.resets_at };
}

/** The signed-in user's balance; null when unlimited. Throws if it can't be read. */
export async function fetchCredits(token: string, signal?: AbortSignal): Promise<Credits | null> {
  const res = await fetch(`${API_URL}/credits`, { signal, headers: { Authorization: `Bearer ${token}` } });
  if (!res.ok) throw new Error(`GET /credits: ${res.status}`);
  return toCredits((await res.json()) as CreditsResponse);
}

const plural = new Intl.PluralRules(LOCALE);

export function creditsLabel(balance: number): string {
  if (balance <= 0) return "انتهت أسئلتك المجانية";
  const n = formatNumber(balance);
  switch (plural.select(balance)) {
    case "one":
      return "متبقٍ لك سؤال مجاني واحد";
    case "two":
      return "متبقٍ لك سؤالان مجانيان";
    case "few":
      return `متبقٍ لك ${n} أسئلة مجانية`;
    case "many":
      return `متبقٍ لك ${n} سؤالًا مجانيًا`;
    default:
      return `متبقٍ لك ${n} سؤال مجاني`;
  }
}

/** The renewal day in Cairo, where the credit month starts. */
export function renewalDate(resetsAt: string): string {
  return formatDate(resetsAt, { dateStyle: "long", timeZone: "Africa/Cairo" });
}

/**
 * The balance to show when a question ended without a final reply, which is
 * the only event that carries the refunded number. Same rule as the server:
 * its own `error` event always gives the credit back; a stop or a lost
 * connection only before the first sentence. Any other ending (the server
 * stopped) gives it back later, not now. Null: nothing was charged.
 */
export function balanceAfterFailure(
  afterCharge: number | null,
  sawSentence: boolean,
  err: unknown,
): number | null {
  if (afterCharge === null) return null;
  const kind = err instanceof ChatApiError ? err.message : (err as Error)?.name;
  const refunded = kind === "service" || (!sawSentence && (kind === "AbortError" || kind === "network"));
  return refunded ? afterCharge + 1 : afterCharge;
}

/**
 * A new `Idempotency-Key`: a UUID, which the API requires. `randomUUID` exists
 * only on HTTPS and localhost, so a phone on the local network needs the rest.
 */
export function newQuestionKey(): string {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const b = crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6] & 0x0f) | 0x40;
  b[8] = (b[8] & 0x3f) | 0x80;
  const hex = Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
  return hex.replace(/^(.{8})(.{4})(.{4})(.{4})(.{12})$/, "$1-$2-$3-$4-$5");
}
