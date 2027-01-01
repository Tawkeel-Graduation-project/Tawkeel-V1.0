/**
 * Guest access to the legal assistant (SCRUM-539; backend SCRUM-538, docs/auth.md).
 *
 *   POST {API}/guest/session  { device_id }       201 { guest_token, notice: { version, accepted } }
 *                                                 403 captcha_failed, 429 rate_limited
 *   GET  {API}/guest/session  (guest token)       { ..., notice }     401 guest_session_invalid
 *   POST {API}/guest/notice   { version }         { ..., notice }     409 stale_version
 *   POST {API}/guest/claim    (user token + X-Guest-Token)
 *                                                 { conversations_moved }   401, 403, 429, 503
 *
 * The guest token (`gst_…`) is kept in sessionStorage: it lasts for this tab,
 * survives a reload, and is sent only to /guest routes. The device id is a
 * random id in localStorage (no personal data) for the per-device limits.
 * The backend checks the session, the notice and the limits; this only asks.
 *
 * Without NEXT_PUBLIC_API_URL (practice mode) a fake session answers.
 */

export const GUEST_TOKEN_KEY = "tawkeel.guestToken";
/** Which conversation this guest session is about (#398, keep-chat.ts). */
export const GUEST_CHAT_KEY = "tawkeel.guestChat";
export const DEVICE_ID_KEY = "tawkeel.deviceId";

/** Read when called (not at import), so tests can set the URL. */
function apiUrl(): string | undefined {
  return process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");
}

export interface GuestNoticeState {
  version: string;
  accepted: boolean;
}

export interface GuestSessionResult {
  token: string;
  notice: GuestNoticeState;
  /** True when a stored session had expired and a new one was started. */
  expired: boolean;
}

export type GuestErrorCode =
  | "network"
  | "rate_limited"
  | "captcha_failed"
  | "session_invalid"
  | "stale_version"
  // Claim only (#393): about the user's own token, not the guest's.
  | "login_required"
  | "not_client"
  | "unknown";

export class GuestError extends Error {
  constructor(
    public code: GuestErrorCode,
    /** The backend's Arabic message, shown as is when present. */
    public messageAr?: string,
    public retryable = true,
  ) {
    super(code);
  }
}

// --- storage ------------------------------------------------------------------
function session(): Storage | null {
  try {
    return typeof sessionStorage === "undefined" ? null : sessionStorage;
  } catch {
    return null;
  }
}

function local(): Storage | null {
  try {
    return typeof localStorage === "undefined" ? null : localStorage;
  } catch {
    return null;
  }
}

export function readGuestToken(): string | null {
  try {
    return session()?.getItem(GUEST_TOKEN_KEY) ?? null;
  } catch {
    return null;
  }
}

function saveGuestToken(token: string) {
  try {
    session()?.setItem(GUEST_TOKEN_KEY, token);
  } catch {
    /* storage unavailable: the session lasts until the page is reloaded */
  }
}

/** Forget the guest session, and with it the chat it was about. */
export function clearGuestToken() {
  try {
    session()?.removeItem(GUEST_TOKEN_KEY);
    session()?.removeItem(GUEST_CHAT_KEY);
  } catch {
    /* ignore */
  }
}

function randomId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") return crypto.randomUUID();
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}${Math.random().toString(36).slice(2)}`;
}

function deviceId(): string {
  const store = local();
  try {
    const existing = store?.getItem(DEVICE_ID_KEY);
    if (existing && existing.length >= 8 && existing.length <= 128) return existing;
    const id = randomId();
    store?.setItem(DEVICE_ID_KEY, id);
    return id;
  } catch {
    return randomId();
  }
}

// --- backend ------------------------------------------------------------------
interface ErrorDetail {
  code?: unknown;
  message_ar?: unknown;
  retryable?: unknown;
}

async function detailOf(res: Response): Promise<ErrorDetail> {
  try {
    const body = (await res.clone().json()) as { detail?: unknown };
    return body?.detail && typeof body.detail === "object" ? (body.detail as ErrorDetail) : {};
  } catch {
    return {};
  }
}

/** The GuestError for a failed response. A 401 also forgets the token. */
async function failure(res: Response): Promise<GuestError> {
  const detail = await detailOf(res);
  const messageAr = typeof detail.message_ar === "string" && detail.message_ar.trim() ? detail.message_ar : undefined;
  const retryable = typeof detail.retryable === "boolean" ? detail.retryable : true;
  if (res.status === 401) {
    clearGuestToken();
    return new GuestError("session_invalid", messageAr);
  }
  if (res.status === 409 && detail.code === "stale_version") return new GuestError("stale_version");
  if (res.status === 429) return new GuestError("rate_limited", messageAr, retryable);
  if (res.status === 403 && detail.code === "captcha_failed") return new GuestError("captcha_failed", messageAr, retryable);
  return new GuestError("unknown", messageAr, retryable);
}

async function send(path: string, init: RequestInit, token: string | null): Promise<Response> {
  let res: Response;
  try {
    res = await fetch(apiUrl() + path, {
      ...init,
      cache: "no-store",
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
    });
  } catch {
    throw new GuestError("network");
  }
  if (!res.ok) throw await failure(res);
  return res;
}

async function startSession(): Promise<{ token: string; notice: GuestNoticeState }> {
  const res = await send("/guest/session", { method: "POST", body: JSON.stringify({ device_id: deviceId() }) }, null);
  const data = (await res.json()) as { guest_token: string; notice: GuestNoticeState };
  saveGuestToken(data.guest_token);
  return { token: data.guest_token, notice: data.notice };
}

/**
 * The guest session for this tab: the stored one if it is still active,
 * otherwise a new one. `expired` tells the screen to say the old chat is gone
 * (docs/auth.md, "Frontend on a guest 401").
 */
export function ensureGuestSession(): Promise<GuestSessionResult> {
  // One call at a time, so a double mount (React Strict Mode) or a quick
  // retry never starts two sessions.
  inFlight ??= resolveSession().finally(() => {
    inFlight = null;
  });
  return inFlight;
}

let inFlight: Promise<GuestSessionResult> | null = null;

async function resolveSession(): Promise<GuestSessionResult> {
  if (!apiUrl()) return practice.ensure();
  const stored = readGuestToken();
  if (stored) {
    try {
      const res = await send("/guest/session", { method: "GET" }, stored);
      const data = (await res.json()) as { notice: GuestNoticeState };
      return { token: stored, notice: data.notice, expired: false };
    } catch (err) {
      if (!(err instanceof GuestError && err.code === "session_invalid")) throw err;
      const fresh = await startSession();
      return { ...fresh, expired: true };
    }
  }
  return { ...(await startSession()), expired: false };
}

/** Accept the guest notice at the version the guest was shown. */
export async function acceptGuestNotice(token: string, version: string): Promise<void> {
  if (!apiUrl()) return practice.accept();
  await send("/guest/notice", { method: "POST", body: JSON.stringify({ version }) }, token);
}

/**
 * The guest opened the log-in dialog (#393): asking for the session counts as
 * activity, so it doesn't go idle while they fill in the form. False only when
 * the session has already ended.
 */
export async function refreshGuestSession(token: string): Promise<boolean> {
  if (!apiUrl()) return true;
  try {
    await send("/guest/session", { method: "GET" }, token);
    return true;
  } catch (err) {
    return !(err instanceof GuestError && err.code === "session_invalid");
  }
}

/**
 * Move the guest's chats into the signed-in client's account (SCRUM-544).
 * Two tokens are involved, so a 401 is about the guest session only when the
 * backend says so. The guest token is never dropped here: the caller decides.
 */
export async function claimGuestChat(guestToken: string, userToken: string): Promise<void> {
  if (!apiUrl()) return;
  let res: Response;
  try {
    res = await fetch(`${apiUrl()}/guest/claim`, {
      method: "POST",
      cache: "no-store",
      headers: { Authorization: `Bearer ${userToken}`, "X-Guest-Token": guestToken },
    });
  } catch {
    throw new GuestError("network");
  }
  if (res.ok) return;
  const { code, message_ar } = await detailOf(res);
  const messageAr = typeof message_ar === "string" && message_ar.trim() ? message_ar : undefined;
  if (res.status === 401) throw new GuestError(code === "guest_session_invalid" ? "session_invalid" : "login_required");
  if (res.status === 403) throw new GuestError("not_client");
  throw new GuestError(res.status === 429 ? "rate_limited" : "unknown", messageAr);
}

// --- practice mode ----------------------------------------------------------------
const PRACTICE_ACCEPTED_KEY = "tawkeel.guestNoticePractice";

const practice = {
  async ensure(): Promise<GuestSessionResult> {
    await new Promise((r) => setTimeout(r, 300));
    const token = readGuestToken() ?? "gst_practice";
    saveGuestToken(token);
    const accepted = session()?.getItem(PRACTICE_ACCEPTED_KEY) === "1";
    return { token, notice: { version: "practice-guest_notice", accepted }, expired: false };
  },
  async accept(): Promise<void> {
    try {
      session()?.setItem(PRACTICE_ACCEPTED_KEY, "1");
    } catch {
      /* ignore */
    }
  },
};
