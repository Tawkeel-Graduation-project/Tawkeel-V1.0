/**
 * The lawyer's own identity verification (SCRUM-546 screen; backend SCRUM-548
 * and SCRUM-556; story SCRUM-494). Contract: docs/verification.md.
 *
 * With NEXT_PUBLIC_API_URL set:
 *
 *   GET  {API}/lawyer/verification                 -> VerificationState
 *   PUT  {API}/lawyer/verification/documents/{kind} -> VerificationState
 *        The body is the file itself with its own Content-Type (JPEG, PNG or
 *        PDF, at most 5 MiB). Not multipart. Replaces an earlier file of that kind.
 *        413 too_large / 415 unsupported_type / 422 invalid_document
 *        429 rate_limited (+ Retry-After)
 *   POST {API}/lawyer/verification/submit          -> VerificationState (pending)
 *        409 { code: "incomplete", missing: [...] } -> images or profile fields missing
 *   409 { code: "verification_locked" } on upload or submit while pending or approved.
 *
 * The lawyer never gets an image back: the API only says which ones are on
 * file. The checks in the browser (type, size) only save a wasted upload; the
 * server decides. Only the document kind goes in the URL.
 *
 * Without a backend (practice mode) the state lives in memory only.
 */

import { errorCode, noticeConsentRequired } from "@/lib/legal/api";
import { getLawyerProfile } from "@/lib/lawyer/profile";

export type DocKind = "bar_card" | "id_front" | "id_back" | "selfie";

/** Same order as the backend's `DOC_KINDS`. */
export const DOC_KINDS: DocKind[] = ["bar_card", "id_front", "id_back", "selfie"];

export const DOC_COPY: Record<DocKind, { title: string; hint: string }> = {
  bar_card: { title: "كارنيه النقابة", hint: "صورة واضحة للوجه الذي يظهر عليه الاسم ورقم القيد." },
  id_front: { title: "البطاقة الشخصية: الوجه", hint: "الوجه الذي عليه الصورة والاسم والرقم القومي." },
  id_back: { title: "البطاقة الشخصية: الظهر", hint: "الوجه الخلفي للبطاقة نفسها." },
  selfie: { title: "صورة شخصية مع البطاقة", hint: "صورة لوجهك وأنت تمسك البطاقة بجانبه، وكلاهما واضح." },
};

export type VerificationStatus = "not_submitted" | "pending" | "approved" | "rejected";

/** Same codes as the backend's `RejectionReason`. */
export const REJECTION_REASONS = [
  "unreadable_document",
  "mismatch_name",
  "invalid_bar_card",
  "selfie_mismatch",
  "other",
] as const;

export type RejectionReason = (typeof REJECTION_REASONS)[number];

/** What the lawyer reads, and what to do about it. */
export const REJECTION_COPY: Record<RejectionReason, string> = {
  unreadable_document: "أحد المستندات غير واضح أو لا يمكن قراءته. ارفع صورة أوضح له.",
  mismatch_name: "الاسم في ملفك لا يطابق الاسم في المستندات. صحّح الاسم في ملفك المهني أو ارفع المستند الصحيح.",
  invalid_bar_card: "لم نتمكن من التحقق من كارنيه النقابة أو رقم القيد. راجع الرقم وارفع صورة الكارنيه مرة أخرى.",
  selfie_mismatch: "الصورة الشخصية لا تطابق صورة البطاقة. التقط صورة جديدة وأنت تمسك البطاقة.",
  other: "رفض فريق المراجعة الطلب. اقرأ الملاحظة أدناه.",
};

/** Same as the backend's `MAX_VERIFICATION_DOC_BYTES`. */
export const MAX_DOC_BYTES = 5 * 1024 * 1024;
/** What the API accepts, and the file picker's `accept`. */
export const ACCEPTED_TYPES = ["image/jpeg", "image/png", "application/pdf"] as const;

export interface VerificationState {
  status: VerificationStatus;
  submittedAt: string | null;
  decidedAt: string | null;
  /** Only while rejected. An unknown code reads as "other". */
  rejectionReason: RejectionReason | null;
  /** The admin's note, shown as plain text. Only while rejected. */
  rejectionNote: string | null;
  documents: Record<DocKind, boolean>;
  /** Rejected only: the images are deleted at this time unless sent again. */
  documentsExpireAt: string | null;
}

/** Uploads and submitting are allowed only before a submission or after a rejection. */
export function canEdit(status: VerificationStatus): boolean {
  return status === "not_submitted" || status === "rejected";
}

// --- what is still missing ------------------------------------------------------

/** Arabic names for the codes in a 409 `incomplete` `missing` list. */
export const MISSING_LABELS: Record<string, string> = {
  ...Object.fromEntries(DOC_KINDS.map((k) => [k, DOC_COPY[k].title])),
  full_name: "الاسم",
  niches: "التخصصات",
  city: "المدينة",
  bar_card_number: "رقم القيد",
};

export function missingLabels(missing: string[]): string[] {
  return missing.map((code) => MISSING_LABELS[code] ?? code);
}

/** The profile fields that live on the profile page, not on this screen. */
export const PROFILE_PAGE_FIELDS = ["full_name", "niches", "city"] as const;

/**
 * What submit would refuse, in the API's codes (same order as the backend):
 * images first, then name, niches and city, then the bar card number.
 */
export function missingForSubmit(
  documents: Record<DocKind, boolean>,
  profile: { fullName: string | null; niches: string[]; city: string | null; barCardNumber: string | null },
): string[] {
  const missing: string[] = DOC_KINDS.filter((k) => !documents[k]);
  if (!profile.fullName?.trim()) missing.push("full_name");
  if (profile.niches.length === 0) missing.push("niches");
  if (!profile.city?.trim()) missing.push("city");
  if (!profile.barCardNumber?.trim()) missing.push("bar_card_number");
  return missing;
}

// --- files ------------------------------------------------------------------------

export type FileProblem = "empty" | "type" | "too_large";

export const fileProblemCopy: Record<FileProblem, string> = {
  empty: "الملف فارغ. اختر الملف مرة أخرى.",
  type: "نوع الملف غير مقبول. المقبول صور JPEG أو PNG وملفات PDF فقط.",
  too_large: "حجم الملف أكبر من 5 ميجابايت. صغّر الصورة أو التقطها بدقة أقل.",
};

/** Problems we can see before uploading. The server checks again (and more). */
export function checkFile(file: { type: string; size: number }): FileProblem | null {
  if (!(ACCEPTED_TYPES as readonly string[]).includes(file.type)) return "type";
  if (file.size === 0) return "empty";
  if (file.size > MAX_DOC_BYTES) return "too_large";
  return null;
}

// --- errors -----------------------------------------------------------------------

export type VerificationErrorCode =
  | "unauthorized"
  | "no_profile"
  | "locked"
  | "incomplete"
  | "invalid_file"
  | "rate_limited"
  | "consent_required"
  | "network"
  | "unknown";

export class VerificationApiError extends Error {
  constructor(
    public code: VerificationErrorCode,
    /** For incomplete: the API's codes of what is missing. */
    public missing: string[] = [],
    /** For rate_limited: seconds to wait, if the server said. */
    public retryAfter: number | null = null,
  ) {
    super(code);
    this.name = "VerificationApiError";
  }
}

export const verificationErrorCopy: Record<VerificationErrorCode, string> = {
  unauthorized: "انتهت جلستك. يرجى تسجيل الدخول مرة أخرى.",
  no_profile: "لا يوجد ملف محامٍ مرتبط بحسابك. تواصل مع فريق توكيل.",
  locked: "مستنداتك قيد المراجعة أو تم توثيقها بالفعل، فلا يمكن تغييرها الآن. حدّث الصفحة.",
  incomplete: "لا يمكن الإرسال قبل استكمال كل البيانات والمستندات.",
  invalid_file: "تعذّر قبول الملف. ارفع صورة JPEG أو PNG أو ملف PDF واضحاً، أقل من 5 ميجابايت.",
  rate_limited: "رفعت ملفات كثيرة خلال وقت قصير. انتظر قليلاً ثم حاول مرة أخرى.",
  consent_required: "يجب الموافقة على الشروط المحدّثة أولاً. بعد الموافقة، أعد المحاولة.",
  network: "تعذّر الاتصال بالخادم. تحقّق من اتصالك بالإنترنت ثم أعد المحاولة.",
  unknown: "حدث خطأ غير متوقع. يرجى المحاولة مرة أخرى.",
};

export function verificationErrorMessage(err: unknown): string {
  if (!(err instanceof VerificationApiError)) return verificationErrorCopy.unknown;
  if (err.code === "incomplete" && err.missing.length > 0)
    return `لا يمكن الإرسال قبل استكمال: ${missingLabels(err.missing).join("، ")}.`;
  if (err.code === "rate_limited" && err.retryAfter) {
    const minutes = Math.ceil(err.retryAfter / 60);
    return `رفعت ملفات كثيرة خلال وقت قصير. حاول مرة أخرى بعد ${minutes} ${minutes === 1 ? "دقيقة" : "دقائق"}.`;
  }
  return verificationErrorCopy[err.code];
}

async function missingFrom(res: Response): Promise<string[]> {
  try {
    const body = (await res.clone().json()) as { detail?: { missing?: unknown } };
    const missing = body?.detail?.missing;
    return Array.isArray(missing) ? missing.filter((m): m is string => typeof m === "string") : [];
  } catch {
    return [];
  }
}

/** Map a failed response to an error (reads the body without using it up). */
export async function toVerificationError(res: Response): Promise<VerificationApiError> {
  if (await noticeConsentRequired(res)) return new VerificationApiError("consent_required");
  const code = await errorCode(res);
  if (res.status === 401) return new VerificationApiError("unauthorized");
  if (res.status === 404) return new VerificationApiError("no_profile");
  if (res.status === 409 && code === "incomplete") return new VerificationApiError("incomplete", await missingFrom(res));
  if (res.status === 409 && code === "verification_locked") return new VerificationApiError("locked");
  if (res.status === 413 || res.status === 415 || (res.status === 422 && code === "invalid_document"))
    return new VerificationApiError("invalid_file");
  if (res.status === 429) {
    const seconds = Number(res.headers.get("Retry-After"));
    return new VerificationApiError("rate_limited", [], Number.isFinite(seconds) && seconds > 0 ? seconds : null);
  }
  return new VerificationApiError("unknown");
}

// --- real backend ---------------------------------------------------------------------

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

export interface VerificationResponse {
  status: VerificationStatus;
  submitted_at: string | null;
  decided_at: string | null;
  rejection_reason_code: string | null;
  rejection_note: string | null;
  documents: Record<DocKind, boolean>;
  documents_expire_at: string | null;
}

export function fromResponse(data: VerificationResponse): VerificationState {
  const reason = data.rejection_reason_code;
  return {
    status: data.status,
    submittedAt: data.submitted_at,
    decidedAt: data.decided_at,
    rejectionReason: reason
      ? (REJECTION_REASONS as readonly string[]).includes(reason)
        ? (reason as RejectionReason)
        : "other"
      : null,
    rejectionNote: data.rejection_note?.trim() || null,
    documents: {
      bar_card: Boolean(data.documents?.bar_card),
      id_front: Boolean(data.documents?.id_front),
      id_back: Boolean(data.documents?.id_back),
      selfie: Boolean(data.documents?.selfie),
    },
    documentsExpireAt: data.documents_expire_at,
  };
}

async function send(path: string, token: string | null, init: RequestInit = {}): Promise<VerificationState> {
  let res: Response;
  try {
    res = await fetch(`${API_URL}${path}`, {
      ...init,
      cache: "no-store",
      headers: { ...(init.headers as Record<string, string> | undefined), ...(token ? { Authorization: `Bearer ${token}` } : {}) },
    });
  } catch {
    throw new VerificationApiError("network");
  }
  if (!res.ok) throw await toVerificationError(res);
  return fromResponse((await res.json()) as VerificationResponse);
}

// --- practice mode ---------------------------------------------------------------------

const delay = () => new Promise((r) => setTimeout(r, 300));

let practice: VerificationState = {
  status: "not_submitted",
  submittedAt: null,
  decidedAt: null,
  rejectionReason: null,
  rejectionNote: null,
  documents: { bar_card: false, id_front: false, id_back: false, selfie: false },
  documentsExpireAt: null,
};

const copy = (s: VerificationState): VerificationState => ({ ...s, documents: { ...s.documents } });

function requireEditable() {
  if (!canEdit(practice.status)) throw new VerificationApiError("locked");
}

// --- public API ------------------------------------------------------------------------

export async function getVerification(token: string | null): Promise<VerificationState> {
  if (!API_URL) {
    await delay();
    return copy(practice);
  }
  return send("/lawyer/verification", token);
}

/** Upload (or replace) one document. Check it with `checkFile` first. */
export async function uploadVerificationDocument(
  token: string | null,
  kind: DocKind,
  file: File,
): Promise<VerificationState> {
  if (!DOC_KINDS.includes(kind)) throw new VerificationApiError("unknown");
  if (!API_URL) {
    await delay();
    requireEditable();
    if (checkFile(file)) throw new VerificationApiError("invalid_file");
    practice = copy(practice);
    practice.documents[kind] = true;
    return copy(practice);
  }
  return send(`/lawyer/verification/documents/${kind}`, token, {
    method: "PUT",
    headers: { "Content-Type": file.type },
    body: file, // the file itself: never FormData (the API refuses multipart)
  });
}

/** Send the documents for review: the status becomes pending. */
export async function submitVerification(token: string | null): Promise<VerificationState> {
  if (!API_URL) {
    await delay();
    requireEditable();
    const profile = await getLawyerProfile(null);
    const missing = missingForSubmit(practice.documents, profile);
    if (missing.length > 0) throw new VerificationApiError("incomplete", missing);
    practice = {
      ...copy(practice),
      status: "pending",
      submittedAt: new Date().toISOString(),
      decidedAt: null,
      rejectionReason: null,
      rejectionNote: null,
      documentsExpireAt: null,
    };
    return copy(practice);
  }
  return send("/lawyer/verification/submit", token, { method: "POST" });
}
