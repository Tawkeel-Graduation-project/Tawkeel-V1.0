/**
 * Admin review of lawyer verification documents (SCRUM-549 screen, backend
 * SCRUM-548, story SCRUM-494, PRD A1).
 *
 *   GET  {API}/admin/verification/queue?limit=&offset=
 *     -> pending lawyers, oldest submission first, with which images are on file
 *        (read page by page, so the screen shows the whole queue)
 *   GET  {API}/admin/lawyers/{id}/verification-docs/{kind}
 *     -> one decrypted image (or PDF). Every view is written to the audit log,
 *        so the screen loads a document only when the admin opens it.
 *   POST {API}/admin/lawyers/{id}/verification/approve
 *   POST {API}/admin/lawyers/{id}/verification/reject  { reason_code, note }
 *     409 { code: "not_pending" } -> already decided (e.g. by another admin)
 *     409 (plain detail)          -> profile incomplete (name, niches or city)
 *     403 { code: "self_review" } -> an admin cannot review their own profile
 *
 * Admin only: the backend checks the role on every call. Ids in the URL are
 * profile ids, never names or emails. Practice mode (no API) has an empty queue.
 */

import { errorCode, noticeConsentRequired } from "@/lib/legal/api";

export type DocKind = "bar_card" | "id_front" | "id_back" | "selfie";

export const DOC_KINDS: DocKind[] = ["bar_card", "id_front", "id_back", "selfie"];

export const DOC_LABELS: Record<DocKind, string> = {
  bar_card: "كارنيه النقابة",
  id_front: "البطاقة الشخصية (الوجه)",
  id_back: "البطاقة الشخصية (الظهر)",
  selfie: "صورة شخصية مع البطاقة",
};

/** Same codes as the backend's `RejectionReason`; the lawyer sees the reason. */
export const REJECTION_REASONS = [
  "unreadable_document",
  "mismatch_name",
  "invalid_bar_card",
  "selfie_mismatch",
  "other",
] as const;

export type RejectionReason = (typeof REJECTION_REASONS)[number];

export const REJECTION_LABELS: Record<RejectionReason, string> = {
  unreadable_document: "مستند غير واضح أو غير مقروء",
  mismatch_name: "الاسم لا يطابق المستندات",
  invalid_bar_card: "كارنيه النقابة غير صالح",
  selfie_mismatch: "الصورة الشخصية لا تطابق البطاقة",
  other: "سبب آخر",
};

/** Same as the backend's `REJECTION_NOTE_MAX`. */
export const REJECTION_NOTE_MAX = 500;

export interface QueueItem {
  profileId: string;
  fullName: string | null;
  email: string;
  barCardNumber: string | null;
  city: string | null;
  niches: string[];
  submittedAt: string | null;
  documents: Record<DocKind, boolean>;
}

export type ReviewErrorCode =
  | "unauthorized"
  | "forbidden"
  | "self_review"
  | "not_pending"
  | "incomplete"
  | "not_found"
  | "invalid"
  | "consent_required"
  | "network"
  | "unknown";

export class ReviewApiError extends Error {
  constructor(public code: ReviewErrorCode) {
    super(code);
    this.name = "ReviewApiError";
  }
}

export const reviewErrorCopy: Record<ReviewErrorCode, string> = {
  unauthorized: "انتهت جلستك. يرجى تسجيل الدخول مرة أخرى.",
  forbidden: "ليست لديك صلاحية مراجعة طلبات التحقق.",
  self_review: "لا يمكنك مراجعة ملفك أنت.",
  not_pending: "تم البت في هذا الطلب بالفعل، ربما من مشرف آخر. حدّث القائمة.",
  incomplete: "ملف المحامي ينقصه الاسم أو التخصصات أو المدينة، فلا يمكن اعتماده بعد.",
  not_found: "لم نعثر على هذا الملف أو المستند.",
  invalid: "لم يقبل الخادم البيانات. راجع السبب والملاحظة ثم أعد المحاولة.",
  consent_required: "يجب الموافقة على الشروط المحدّثة أولاً. بعد الموافقة، أعد المحاولة.",
  network: "تعذّر الاتصال بالخادم. تحقّق من اتصالك بالإنترنت ثم أعد المحاولة.",
  unknown: "حدث خطأ غير متوقع. يرجى المحاولة مرة أخرى.",
};

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

interface QueueItemResponse {
  profile_id: string;
  full_name: string | null;
  email: string;
  bar_card_number: string | null;
  city: string | null;
  niches: string[] | null;
  submitted_at: string | null;
  documents: Record<DocKind, boolean>;
}

function authHeaders(token: string | null): Record<string, string> {
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function errorFrom(res: Response): Promise<ReviewApiError> {
  if (await noticeConsentRequired(res)) return new ReviewApiError("consent_required");
  const code = await errorCode(res);
  if (res.status === 403) return new ReviewApiError(code === "self_review" ? "self_review" : "forbidden");
  if (res.status === 409) return new ReviewApiError(code === "not_pending" ? "not_pending" : "incomplete");
  const byStatus: Record<number, ReviewErrorCode> = { 401: "unauthorized", 404: "not_found", 422: "invalid" };
  return new ReviewApiError(byStatus[res.status] ?? "unknown");
}

async function send(path: string, token: string | null, init: RequestInit = {}): Promise<Response> {
  let res: Response;
  try {
    res = await fetch(`${API_URL}${path}`, {
      ...init,
      headers: { ...(init.headers as Record<string, string> | undefined), ...authHeaders(token) },
      cache: "no-store",
    });
  } catch {
    throw new ReviewApiError("network");
  }
  if (!res.ok) throw await errorFrom(res);
  return res;
}

function fromResponse(r: QueueItemResponse): QueueItem {
  return {
    profileId: r.profile_id,
    fullName: r.full_name,
    email: r.email,
    barCardNumber: r.bar_card_number,
    city: r.city,
    niches: r.niches ?? [],
    submittedAt: r.submitted_at,
    documents: r.documents,
  };
}

/** Same as the backend's `ADMIN_LIST_MAX_LIMIT` (the largest page it serves). */
export const QUEUE_PAGE_SIZE = 100;
const QUEUE_MAX_PAGES = 20;

/** The whole pending queue, oldest first, read page by page. */
export async function listVerificationQueue(token: string | null): Promise<QueueItem[]> {
  if (!API_URL) return [];
  const items: QueueItem[] = [];
  for (let page = 0; page < QUEUE_MAX_PAGES; page++) {
    const query = `?limit=${QUEUE_PAGE_SIZE}&offset=${page * QUEUE_PAGE_SIZE}`;
    const res = await send(`/admin/verification/queue${query}`, token);
    const rows = (await res.json()) as QueueItemResponse[];
    items.push(...rows.map(fromResponse));
    if (rows.length < QUEUE_PAGE_SIZE) break;
  }
  return items;
}

/** The decrypted document as a Blob. The caller makes (and revokes) the object URL. */
export async function loadVerificationDocument(
  profileId: string,
  kind: DocKind,
  token: string | null,
): Promise<Blob> {
  if (!API_URL) throw new ReviewApiError("not_found");
  const res = await send(
    `/admin/lawyers/${encodeURIComponent(profileId)}/verification-docs/${encodeURIComponent(kind)}`,
    token,
  );
  return res.blob();
}

export async function approveVerification(profileId: string, token: string | null): Promise<void> {
  if (!API_URL) throw new ReviewApiError("network");
  await send(`/admin/lawyers/${encodeURIComponent(profileId)}/verification/approve`, token, { method: "POST" });
}

/** Problem with a rejection before it is sent, or null when it can be sent. */
export function rejectionProblem(reason: RejectionReason | "", note: string): string | null {
  if (!reason) return "اختر سبب الرفض.";
  if (note.trim().length > REJECTION_NOTE_MAX) return `الحد الأقصى ${REJECTION_NOTE_MAX} حرفاً.`;
  if (reason === "other" && !note.trim()) return "اكتب ملاحظة توضّح السبب للمحامي.";
  return null;
}

export async function rejectVerification(
  profileId: string,
  reason: RejectionReason,
  note: string,
  token: string | null,
): Promise<void> {
  if (rejectionProblem(reason, note)) throw new ReviewApiError("invalid");
  if (!API_URL) throw new ReviewApiError("network");
  const trimmed = note.trim();
  await send(`/admin/lawyers/${encodeURIComponent(profileId)}/verification/reject`, token, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ reason_code: reason, note: trimmed || null }),
  });
}
