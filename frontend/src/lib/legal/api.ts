/**
 * Legal texts and consents (SCRUM-559; backend SCRUM-558).
 *
 * When NEXT_PUBLIC_API_URL is set, requests go to the FastAPI backend:
 *
 *   GET  {API}/legal/{doc}      doc: terms | privacy | share_summary | guest_notice
 *     200 -> { doc, version, text (Arabic Markdown), sha256 }
 *   POST {API}/me/consents      { type: "terms" | "privacy", version }
 *     201 -> consent (200 if already accepted)
 *     409 -> { detail: { code: "stale_version", versions } }
 *   GET  {API}/auth/me          -> { ..., consent_required: ["terms", ...] }
 *
 * Every client / lawyer route answers 403
 *   { detail: { code: "consent_required", missing, versions } }
 * until the current terms and privacy notice are accepted. The API helpers
 * call `noticeConsentRequired` on a 403, and <ConsentGate> asks again.
 *
 * Without NEXT_PUBLIC_API_URL a browser-only mock answers instead: practice
 * texts, and nothing is ever missing.
 */

/** guest_notice is accepted once per guest session (SCRUM-539, lib/guest/session.ts). */
export type LegalDoc = "terms" | "privacy" | "share_summary" | "guest_notice";
/** Accepted once per account; share_summary is accepted on approve and send. */
export type AccountDoc = "terms" | "privacy";

export interface LegalText {
  doc: LegalDoc;
  version: string;
  /** Arabic Markdown. */
  text: string;
}

export type LegalErrorCode = "stale_version" | "unauthorized" | "network" | "unknown";

export class LegalError extends Error {
  constructor(public code: LegalErrorCode) {
    super(code);
  }
}

export const LEGAL_DOC_TITLES: Record<LegalDoc, string> = {
  terms: "شروط الاستخدام",
  privacy: "إشعار الخصوصية",
  share_summary: "الموافقة على مشاركة الملخص مع المحامي",
  guest_notice: "إشعار استخدام المساعد القانوني للزوار",
};

/** Fired on `window` when the backend says a consent is missing. */
export const CONSENT_REQUIRED_EVENT = "tawkeel:consent-required";

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

export function getLegalText(doc: LegalDoc): Promise<LegalText> {
  return API_URL ? real.text(doc) : mock.text(doc);
}

/** Which account documents the signed-in user still has to accept. */
export function getMissingConsents(token: string | null): Promise<AccountDoc[]> {
  return API_URL ? real.missing(token) : Promise.resolve([]);
}

export function acceptConsent(doc: AccountDoc, version: string, token: string | null): Promise<void> {
  return API_URL ? real.accept(doc, version, token) : Promise.resolve();
}

/** The error `code` inside a FastAPI `{ detail: { code } }` body, if any. */
export async function errorCode(res: Response): Promise<string | null> {
  try {
    const body = (await res.clone().json()) as { detail?: { code?: unknown } };
    return typeof body?.detail?.code === "string" ? body.detail.code : null;
  } catch {
    return null;
  }
}

/**
 * Call on any failed response from a consent-protected route: a 403
 * `consent_required` tells <ConsentGate> to ask for the missing consents.
 * Returns true when that was the reason.
 */
export async function noticeConsentRequired(res: Response): Promise<boolean> {
  if (res.status !== 403 || (await errorCode(res)) !== "consent_required") return false;
  if (typeof window !== "undefined") window.dispatchEvent(new Event(CONSENT_REQUIRED_EVENT));
  return true;
}

// --- real backend -----------------------------------------------------------
async function send(path: string, init: RequestInit = {}, token: string | null = null): Promise<Response> {
  let res: Response;
  try {
    res = await fetch(API_URL + path, {
      ...init,
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
    });
  } catch {
    throw new LegalError("network");
  }
  if (res.ok) return res;
  if (res.status === 401) throw new LegalError("unauthorized");
  if (res.status === 409 && (await errorCode(res)) === "stale_version") throw new LegalError("stale_version");
  throw new LegalError("unknown");
}

const real = {
  async text(doc: LegalDoc): Promise<LegalText> {
    const data = (await (await send(`/legal/${doc}`)).json()) as LegalText;
    return { doc: data.doc, version: data.version, text: data.text };
  },
  async missing(token: string | null): Promise<AccountDoc[]> {
    const me = (await (await send("/auth/me", {}, token)).json()) as { consent_required?: string[] };
    return (me.consent_required ?? []).filter((d): d is AccountDoc => d === "terms" || d === "privacy");
  },
  async accept(doc: AccountDoc, version: string, token: string | null): Promise<void> {
    await send("/me/consents", { method: "POST", body: JSON.stringify({ type: doc, version }) }, token);
  },
};

// --- practice mode ------------------------------------------------------------
const MOCK_NOTE = "> **وضع التجربة:** هذا نص تجريبي. النص الفعلي يأتي من الخادم.";

const MOCK_TEXTS: Record<LegalDoc, string> = {
  terms: `${MOCK_NOTE}\n\n# شروط الاستخدام\n\n- توكيل منصة تساعدك على فهم موقفك القانوني والوصول إلى محامٍ.\n- إجابات المساعد معلومات عامة وليست استشارة قانونية.`,
  privacy: `${MOCK_NOTE}\n\n# إشعار الخصوصية\n\n- نحفظ بيانات حسابك ومحادثاتك وطلباتك.\n- لا يرى المحامي إلا الملخص الذي توافق عليه.`,
  share_summary: `${MOCK_NOTE}\n\n# الموافقة على مشاركة الملخص مع المحامي\n\n- يُرسَل الملخص كما راجعته إلى المحامي الذي تختاره فقط.\n- إذا قبل المحامي الطلب، يرى اسمك وبريدك الإلكتروني ليتواصل معك.`,
  guest_notice: `${MOCK_NOTE}\n\n# إشعار استخدام المساعد القانوني للزوار\n\n- إجابات المساعد معلومات عامة وليست استشارة قانونية.\n- يُرسَل سؤالك إلى خدمة ذكاء اصطناعي خارجية بعد حذف بياناتك الشخصية منه.\n- تُحذف محادثات الزائر بعد انتهاء الجلسة.`,
};

const mock = {
  async text(doc: LegalDoc): Promise<LegalText> {
    await new Promise((r) => setTimeout(r, 300));
    return { doc, version: `practice-${doc}`, text: MOCK_TEXTS[doc] };
  },
};
