/**
 * Email verification and password reset (SCRUM-563; backend SCRUM-562,
 * story SCRUM-499). The emailed links open /verify-email?token=… and
 * /reset-password?token=…
 *
 * With NEXT_PUBLIC_API_URL set:
 *
 *   POST {API}/auth/verify-email         { token }
 *     200 { message_ar }   400 { detail: { code: "invalid_or_expired_token" } }
 *   POST {API}/auth/resend-verification  { email }  -> 202, same answer for any email
 *   POST {API}/auth/forgot-password      { email }  -> 202, same answer for any email
 *   POST {API}/auth/reset-password       { token, new_password }
 *     200 { message_ar }: every older access token stops working
 *     400 invalid_or_expired_token
 *   All: 422 a value the server refuses, 429 too many tries (+ Retry-After)
 *
 * Tokens are one-use secrets: never log them, store them or send them
 * anywhere else.
 *
 * Without a backend (practice mode) a mock answers: no email is sent, and any
 * token works so the screens can be demoed.
 */

export type EmailFlowErrorCode = "invalid_token" | "invalid" | "rate_limited" | "network" | "unknown";

export class EmailFlowError extends Error {
  constructor(
    public code: EmailFlowErrorCode,
    /** Seconds to wait, for rate_limited. */
    public retryAfter: number | null = null,
  ) {
    super(code);
  }
}

const errorCopy: Record<EmailFlowErrorCode, string> = {
  invalid_token: "الرابط غير صالح أو منتهي الصلاحية أو سبق استخدامه. اطلب رابطًا جديدًا.",
  invalid: "لم يقبل الخادم القيمة المدخلة. راجعها ثم أعد المحاولة.",
  rate_limited: "طلبات كثيرة خلال وقت قصير. انتظر قليلًا ثم حاول مرة أخرى.",
  network: "تعذّر الاتصال بالخادم. تحقّق من اتصالك بالإنترنت ثم أعد المحاولة.",
  unknown: "حدث خطأ غير متوقع. يرجى المحاولة مرة أخرى.",
};

/** Arabic message for an error from this module, with the wait time when known. */
export function emailFlowErrorMessage(err: unknown): string {
  if (!(err instanceof EmailFlowError)) return errorCopy.unknown;
  if (err.code === "rate_limited" && err.retryAfter) {
    const minutes = Math.max(1, Math.ceil(err.retryAfter / 60));
    return `طلبات كثيرة خلال وقت قصير. حاول مرة أخرى بعد ${minutes} دقيقة تقريبًا.`;
  }
  return errorCopy[err.code];
}

/** Shown after forgot-password / resend, whether or not the email has an account. */
export const EMAIL_SENT_MESSAGE =
  "إذا كان هذا البريد مسجلًا لدينا فستصلك رسالة خلال دقائق. تحقّق من صندوق الوارد ومجلد الرسائل غير المرغوب فيها.";

async function detailCode(res: Response): Promise<string | null> {
  try {
    const body = (await res.clone().json()) as { detail?: { code?: unknown } };
    return typeof body?.detail?.code === "string" ? body.detail.code : null;
  } catch {
    return null;
  }
}

/** Turn a failed response into an EmailFlowError. */
export async function toEmailFlowError(res: Response): Promise<EmailFlowError> {
  if (res.status === 400 && (await detailCode(res)) === "invalid_or_expired_token")
    return new EmailFlowError("invalid_token");
  // A token the schema refuses (too long, empty) is just a bad link.
  if (res.status === 422) return new EmailFlowError("invalid");
  if (res.status === 429) {
    const seconds = Number(res.headers.get("Retry-After"));
    return new EmailFlowError("rate_limited", Number.isFinite(seconds) && seconds > 0 ? seconds : null);
  }
  return new EmailFlowError("unknown");
}

/** Same limit as the API (MAX_EMAILED_TOKEN_LENGTH in backend/app/auth/schemas.py). */
export const MAX_TOKEN_LENGTH = 512;

/**
 * Read `token` from the current address once and remove it from the address
 * bar and history, so it doesn't stay in the URL, history or a shared link.
 * Returns null when there is none, or when it can't be a real token (too
 * long: a broken link).
 *
 * `replaceState` gets `null` on purpose: Next's patched replaceState only
 * updates its router (useSearchParams, later navigations) when the state has
 * no Next internals; it copies those itself.
 */
export function takeTokenFromLocation(
  location: Pick<Location, "search" | "pathname" | "hash">,
  history: Pick<History, "replaceState">,
): string | null {
  const params = new URLSearchParams(location.search);
  const token = params.get("token");
  if (token === null) return null;
  params.delete("token");
  const query = params.toString();
  history.replaceState(null, "", location.pathname + (query ? `?${query}` : "") + location.hash);
  const trimmed = token.trim();
  return trimmed && trimmed.length <= MAX_TOKEN_LENGTH ? trimmed : null;
}

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

async function post(path: string, body: unknown): Promise<void> {
  let res: Response;
  try {
    res = await fetch(API_URL + path, {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  } catch {
    throw new EmailFlowError("network");
  }
  if (!res.ok) throw await toEmailFlowError(res);
}

const mockDelay = () => new Promise((r) => setTimeout(r, 500));

export async function verifyEmail(token: string): Promise<void> {
  if (!API_URL) return mockDelay().then(() => undefined);
  await post("/auth/verify-email", { token });
}

export async function resendVerification(email: string): Promise<void> {
  if (!API_URL) return mockDelay().then(() => undefined);
  await post("/auth/resend-verification", { email });
}

export async function forgotPassword(email: string): Promise<void> {
  if (!API_URL) return mockDelay().then(() => undefined);
  await post("/auth/forgot-password", { email });
}

export async function resetPassword(token: string, newPassword: string): Promise<void> {
  if (!API_URL) return mockDelay().then(() => undefined);
  await post("/auth/reset-password", { token, new_password: newPassword });
}

// --- "password changed" notice for the login page ------------------------------
// A session flag, like the "session expired" one: nothing in the URL.
const PASSWORD_RESET_FLAG_KEY = "tawkeel.passwordReset";

export function markPasswordReset() {
  try {
    window.sessionStorage.setItem(PASSWORD_RESET_FLAG_KEY, "1");
  } catch {
    /* storage unavailable: the login page just won't show the notice */
  }
}

/** Returns true once after a successful password reset. */
export function consumePasswordReset(): boolean {
  try {
    const set = window.sessionStorage.getItem(PASSWORD_RESET_FLAG_KEY) === "1";
    window.sessionStorage.removeItem(PASSWORD_RESET_FLAG_KEY);
    return set;
  } catch {
    return false;
  }
}
