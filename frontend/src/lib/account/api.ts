/**
 * The signed-in user's account settings (SCRUM-566; backend SCRUM-565,
 * SCRUM-558 and SCRUM-560; story SCRUM-500, PRD C13).
 *
 * With NEXT_PUBLIC_API_URL set:
 *
 *   GET   {API}/me/account      -> { id, email, full_name, phone, role, created_at }
 *   PATCH {API}/me/account      { full_name?, phone? } (changed fields only)
 *     -> the whole account; 422 a value the server refuses;
 *        403 consent_required (PATCH needs the current consents)
 *   POST  {API}/me/password     { current_password, new_password }
 *     -> { access_token, expires_in }: every older token stops working
 *     403 wrong_password   422 same_password / weak   429 + Retry-After
 *   GET   {API}/me/consents     -> [{ id, type, version, accepted_at, request_id }]
 *   POST  {API}/me/delete-data  { password, confirm: "DELETE" }
 *     -> { status: "deleted", deleted_at, counts }; every token stops working
 *     403 wrong password   409 { code } admin, or a lawyer with open cases   429
 *
 * Wrong passwords here count with login (same rate limit).
 *
 * Email can't be changed yet: PATCH refuses `email` until the change-email flow
 * with verification exists (TODO in backend/app/account/schemas.py).
 *
 * Without a backend (practice mode) the account lives in memory only.
 */

import { errorCode, noticeConsentRequired } from "@/lib/legal/api";

export interface Account {
  id: string;
  email: string;
  fullName: string | null;
  /** Stored as +201XXXXXXXXX. */
  phone: string | null;
  role: string;
  createdAt: string;
}

/** Fields the user can change. `phone: null` clears it. */
export interface AccountChanges {
  fullName?: string;
  phone?: string | null;
}

export type ConsentType = "terms" | "privacy" | "share_summary";

export interface ConsentRecord {
  id: string;
  type: ConsentType | string;
  version: string;
  acceptedAt: string;
  /** Set for a share_summary consent: the request it was given for. */
  requestId: string | null;
}

export interface NewToken {
  token: string;
  /** Epoch ms. */
  expiresAt: number;
}

// Same limits as the API (services/lawyers/profile.py, app/auth/schemas.py).
export const ACCOUNT_LIMITS = {
  nameMin: 2,
  nameMax: 200,
  passwordMin: 8,
  passwordMax: 128,
} as const;

/** What the API wants in `confirm` before it deletes anything. */
export const DELETE_CONFIRM = "DELETE";
/** What the user types to confirm, in Arabic. */
export const DELETE_CONFIRM_WORD = "حذف";

export type AccountErrorCode =
  | "unauthorized"
  | "wrong_password"
  | "same_password"
  | "invalid"
  | "consent_required"
  | "rate_limited"
  | "cannot_delete"
  | "name_locked"
  | "network"
  | "unknown";

export class AccountApiError extends Error {
  constructor(
    public code: AccountErrorCode,
    /** Seconds to wait, for rate_limited. */
    public retryAfter: number | null = null,
  ) {
    super(code);
  }
}

export const accountErrorCopy: Record<AccountErrorCode, string> = {
  unauthorized: "انتهت جلستك. يرجى تسجيل الدخول مرة أخرى.",
  wrong_password: "كلمة المرور الحالية غير صحيحة.",
  same_password: "كلمة المرور الجديدة يجب أن تختلف عن الحالية.",
  invalid: "لم يقبل الخادم بعض القيم. راجع الحقول ثم أعد المحاولة.",
  consent_required: "يجب الموافقة على الشروط المحدّثة أولاً. بعد الموافقة، أعد المحاولة.",
  rate_limited: "محاولات خاطئة كثيرة. انتظر قليلاً ثم حاول مرة أخرى.",
  cannot_delete: "لا يمكن حذف بيانات هذا الحساب الآن. تواصل مع فريق توكيل.",
  name_locked: "لا يمكن تغيير الاسم أثناء مراجعة توثيق حسابك.",
  network: "تعذّر الاتصال بالخادم. تحقّق من اتصالك بالإنترنت ثم أعد المحاولة.",
  unknown: "حدث خطأ غير متوقع. يرجى المحاولة مرة أخرى.",
};

/** The rate-limit message with the wait time, when the server gave one. */
export function accountErrorMessage(err: unknown): string {
  if (!(err instanceof AccountApiError)) return accountErrorCopy.unknown;
  if (err.code === "rate_limited" && err.retryAfter) {
    const minutes = Math.max(1, Math.ceil(err.retryAfter / 60));
    return `محاولات خاطئة كثيرة. حاول مرة أخرى بعد ${minutes} دقيقة تقريباً.`;
  }
  return accountErrorCopy[err.code];
}

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

// --- reading responses -----------------------------------------------------------

interface AccountResponse {
  id: string;
  email: string;
  full_name: string | null;
  phone: string | null;
  role: string;
  created_at: string;
}

interface ConsentResponse {
  id: string;
  type: string;
  version: string;
  accepted_at: string;
  request_id: string | null;
}

interface TokenResponse {
  access_token: string;
  expires_in: number;
}

export function fromAccount(data: AccountResponse): Account {
  return {
    id: data.id,
    email: data.email,
    fullName: data.full_name,
    phone: data.phone,
    role: data.role,
    createdAt: data.created_at,
  };
}

export function fromConsents(data: ConsentResponse[]): ConsentRecord[] {
  return data
    .map((c) => ({
      id: c.id,
      type: c.type,
      version: c.version,
      acceptedAt: c.accepted_at,
      requestId: c.request_id ?? null,
    }))
    .sort((a, b) => Date.parse(b.acceptedAt) - Date.parse(a.acceptedAt));
}

export function fromToken(data: TokenResponse, now = Date.now()): NewToken {
  return { token: data.access_token, expiresAt: now + data.expires_in * 1000 };
}

/** The PATCH body: only the fields that were given; an empty phone clears it. */
export function toAccountBody(changes: AccountChanges): Record<string, unknown> {
  const body: Record<string, unknown> = {};
  if (changes.fullName !== undefined) body.full_name = changes.fullName;
  if (changes.phone !== undefined) body.phone = changes.phone?.trim() ? changes.phone.trim() : null;
  return body;
}

/** A plain-string FastAPI `detail`, if that's what the body holds. */
async function detailText(res: Response): Promise<string | null> {
  try {
    const body = (await res.clone().json()) as { detail?: unknown };
    return typeof body?.detail === "string" ? body.detail : null;
  } catch {
    return null;
  }
}

/** Map a failed response to an error code (reads the body without using it up). */
export async function toAccountError(res: Response): Promise<AccountApiError> {
  if (await noticeConsentRequired(res)) return new AccountApiError("consent_required");
  const code = await errorCode(res);
  if (res.status === 401) return new AccountApiError("unauthorized");
  if (res.status === 403 && (code === "wrong_password" || (await detailText(res)) === "Wrong password"))
    return new AccountApiError("wrong_password");
  if (res.status === 409 && code === "verification_locked") return new AccountApiError("name_locked");
  if (res.status === 409 && (code === "admin_not_deletable" || code === "open_cases"))
    return new AccountApiError("cannot_delete");
  if (res.status === 422) return new AccountApiError(code === "same_password" ? "same_password" : "invalid");
  if (res.status === 429) {
    const seconds = Number(res.headers.get("Retry-After"));
    return new AccountApiError("rate_limited", Number.isFinite(seconds) && seconds > 0 ? seconds : null);
  }
  return new AccountApiError("unknown");
}

async function call<T>(token: string | null, path: string, method: string, body?: unknown): Promise<T> {
  let res: Response;
  try {
    res = await fetch(API_URL + path, {
      method,
      cache: "no-store",
      headers: { "Content-Type": "application/json", ...(token ? { Authorization: `Bearer ${token}` } : {}) },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
  } catch {
    throw new AccountApiError("network");
  }
  if (!res.ok) throw await toAccountError(res);
  return (await res.json()) as T;
}

// --- practice mode -------------------------------------------------------------

const delay = () => new Promise((r) => setTimeout(r, 300));

let practiceAccount: Account = {
  id: "practice-client",
  email: "client@example.com",
  fullName: "أحمد محمود",
  phone: "+201012345678",
  role: "client",
  createdAt: "2026-10-01T09:00:00Z",
};

const practiceConsents: ConsentRecord[] = [
  { id: "c3", type: "share_summary", version: "practice-share_summary", acceptedAt: "2026-11-20T10:15:00Z", requestId: "r1" },
  { id: "c2", type: "privacy", version: "practice-privacy", acceptedAt: "2026-10-01T09:00:00Z", requestId: null },
  { id: "c1", type: "terms", version: "practice-terms", acceptedAt: "2026-10-01T09:00:00Z", requestId: null },
];

/** "01012345678" -> "+201012345678", as the API stores it. */
function practicePhone(raw: string): string {
  const digits = raw.replace(/\D/g, "");
  return `+20${digits.replace(/^(0020|20|0)/, "")}`;
}

// --- public API ----------------------------------------------------------------

export async function getAccount(token: string | null): Promise<Account> {
  if (!API_URL) {
    await delay();
    return { ...practiceAccount };
  }
  return fromAccount(await call<AccountResponse>(token, "/me/account", "GET"));
}

/** Send only what changed; returns the saved account. */
export async function updateAccount(token: string | null, changes: AccountChanges): Promise<Account> {
  if (!API_URL) {
    await delay();
    const body = toAccountBody(changes);
    practiceAccount = {
      ...practiceAccount,
      ...(body.full_name !== undefined ? { fullName: body.full_name as string } : {}),
      ...("phone" in body ? { phone: body.phone ? practicePhone(body.phone as string) : null } : {}),
    };
    return { ...practiceAccount };
  }
  return fromAccount(await call<AccountResponse>(token, "/me/account", "PATCH", toAccountBody(changes)));
}

/** Change the password. Returns the new token: the old one no longer works. */
export async function changePassword(
  token: string | null,
  currentPassword: string,
  newPassword: string,
): Promise<NewToken> {
  if (!API_URL) {
    await delay();
    if (currentPassword === newPassword) throw new AccountApiError("same_password");
    return { token: token ?? "mock.client", expiresAt: Date.now() + 60 * 60 * 1000 };
  }
  return fromToken(
    await call<TokenResponse>(token, "/me/password", "POST", {
      current_password: currentPassword,
      new_password: newPassword,
    }),
  );
}

/** Every consent the user gave, newest first. */
export async function getConsents(token: string | null): Promise<ConsentRecord[]> {
  if (!API_URL) {
    await delay();
    return practiceConsents.map((c) => ({ ...c }));
  }
  return fromConsents(await call<ConsentResponse[]>(token, "/me/consents", "GET"));
}

/** Delete the user's data. Afterwards every token stops working: sign out. */
export async function deleteMyData(token: string | null, password: string): Promise<void> {
  if (!API_URL) {
    await delay();
    return;
  }
  await call<unknown>(token, "/me/delete-data", "POST", { password, confirm: DELETE_CONFIRM });
}
