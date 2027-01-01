/**
 * Lawyer inbox API (SCRUM-357, backend SCRUM-358).
 *
 * With NEXT_PUBLIC_API_URL set, requests go to the FastAPI backend:
 *
 *   GET {API}/lawyer/requests?status=sent      -> the lawyer's requests, newest first
 *     404 -> the signed-in user has no lawyer profile
 *   GET {API}/lawyer/requests/{id}             -> one request
 *     403 / 404 -> not this lawyer's / doesn't exist (shown the same way)
 *   POST {API}/lawyer/requests/{id}/accept     -> the request, with case_id
 *   POST {API}/lawyer/requests/{id}/decline    { reason? } -> the request
 *     409 -> already answered (accepted, declined, expired or cancelled)
 *
 * A lawyer only ever receives the summary snapshot the client approved:
 * never the intake chat, edit history or validation flags.
 *
 * Without a backend (practice mode), the demo lawyer sees every request sent
 * from this browser, whichever mock lawyer the demo client chose.
 */

import type { IntakeFieldKey } from "@/lib/intake/fields";
import { ALL_FIELDS } from "@/lib/intake/fields";
import {
  mockAnswerSentRequest,
  mockSentRequests,
  type CitedArticle,
  type Intake,
  type IntakeFieldValue,
  type SentRequest,
} from "@/lib/intake/api";
import { toRequestStatus, type LawyerRequestStatus } from "@/lib/requests/status";
import { noticeConsentRequired } from "@/lib/legal/api";
import type { WeeklySlot } from "@/lib/availability/slots";

export type LawyerErrorCode =
  | "unauthorized"
  | "no_profile"
  | "not_found"
  | "already_answered"
  | "consent_required"
  | "network"
  | "unknown";

export class LawyerApiError extends Error {
  constructor(public code: LawyerErrorCode) {
    super(code);
  }
}

export const lawyerErrorCopy: Record<LawyerErrorCode, string> = {
  unauthorized: "انتهت جلستك. يرجى تسجيل الدخول مرة أخرى.",
  no_profile: "لا يوجد ملف محامٍ مرتبط بحسابك بعد، لذلك لا يمكن عرض الطلبات.",
  not_found: "لم يتم العثور على هذا الطلب، أو أنه ليس موجهاً إليك.",
  already_answered: "تم الرد على هذا الطلب بالفعل، أو لم يعد متاحاً. حدّث الصفحة لرؤية حالته الآن.",
  consent_required: "يجب الموافقة على الشروط المحدّثة أولاً. بعد الموافقة، أعد المحاولة.",
  network: "تعذّر الاتصال بالخادم. تحقّق من اتصالك بالإنترنت ثم أعد المحاولة.",
  unknown: "حدث خطأ غير متوقع. يرجى المحاولة مرة أخرى.",
};

/** The summary exactly as the client approved it. */
export interface ApprovedSummary {
  fields: Record<IntakeFieldKey, IntakeFieldValue>;
  /** Short paragraph for the lawyer (SCRUM-338); null if none. */
  overview: string | null;
  /** Sources the assistant cited in the client's chat; reference only. */
  citedArticles: CitedArticle[];
  /** Weekly times that suit the client, Cairo time (SCRUM-379); [] if none. */
  preferredTimes: WeeklySlot[];
  approvedAt: string | null;
}

export interface LawyerRequest {
  id: string;
  niche: string | null;
  status: LawyerRequestStatus;
  createdAt: string;
  /** When the lawyer answered; null if they did not. */
  respondedAt: string | null;
  declineReason: string | null;
  /** The case opened when this lawyer accepted (SCRUM-359); null otherwise. */
  caseId: string | null;
  summary: ApprovedSummary | null;
}

/** Inbox filters; `null` = all. */
export type InboxFilter = "sent" | "accepted" | "declined" | null;

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

export function listLawyerRequests(token: string | null, status: InboxFilter = null): Promise<LawyerRequest[]> {
  return API_URL ? real.list(token, status) : mock.list(status);
}

export function getLawyerRequest(id: string, token: string | null): Promise<LawyerRequest> {
  return API_URL ? real.get(id, token) : mock.get(id);
}

/** Longest decline reason the backend accepts (DECLINE_REASON_MAX_LENGTH). */
export const DECLINE_REASON_MAX_LENGTH = 500;

/** Accept a request (SCRUM-348): the backend opens the case (SCRUM-359). */
export function acceptLawyerRequest(id: string, token: string | null): Promise<LawyerRequest> {
  return API_URL ? real.answer(id, "accept", null, token) : mock.answer(id, "accepted", null);
}

/** Decline a request (SCRUM-348); the optional reason is shown to the client. */
export function declineLawyerRequest(id: string, reason: string | null, token: string | null): Promise<LawyerRequest> {
  const cleaned = reason?.trim().slice(0, DECLINE_REASON_MAX_LENGTH) || null;
  return API_URL ? real.answer(id, "decline", cleaned, token) : mock.answer(id, "declined", cleaned);
}

/** Field value for display: null when not provided. */
export function summaryValue(summary: ApprovedSummary | null, field: IntakeFieldKey): string | null {
  const entry = summary?.fields[field];
  return entry?.status === "provided" ? entry.value : null;
}

// --- real backend -------------------------------------------------------------

interface RequestResponse {
  id: string;
  niche: string | null;
  status: string;
  created_at: string;
  responded_at: string | null;
  decline_reason: string | null;
  declined_by_system?: boolean;
  case_id?: string | null;
  summary: Record<string, unknown> | null;
}

function emptyFields(): Record<IntakeFieldKey, IntakeFieldValue> {
  return Object.fromEntries(ALL_FIELDS.map((f) => [f, { status: "not_provided", value: null }])) as Record<
    IntakeFieldKey,
    IntakeFieldValue
  >;
}

/** The backend snapshot (snake_case, possibly from before SCRUM-338). */
export function fromSnapshot(raw: Record<string, unknown> | null): ApprovedSummary | null {
  if (!raw || typeof raw !== "object") return null;
  const fields = emptyFields();
  const rawFields = (raw.fields ?? {}) as Record<string, IntakeFieldValue | undefined>;
  for (const f of ALL_FIELDS) {
    const entry = rawFields[f];
    if (entry?.status === "provided" && typeof entry.value === "string") fields[f] = entry;
  }
  const articles = Array.isArray(raw.cited_articles) ? raw.cited_articles : [];
  // Snapshots from before SCRUM-378 have no structured times.
  const times = Array.isArray(raw.preferred_times_structured) ? raw.preferred_times_structured : [];
  return {
    fields,
    overview: typeof raw.overview === "string" ? raw.overview : null,
    citedArticles: articles.map((a: Record<string, string | null>) => ({
      sourceName: a.source_name ?? null,
      articleNumber: a.article_number ?? null,
      title: a.title ?? null,
    })),
    preferredTimes: times
      .filter(
        (t): t is WeeklySlot =>
          typeof t?.weekday === "number" && typeof t?.start === "string" && typeof t?.end === "string",
      )
      .map(({ weekday, start, end }) => ({ weekday, start, end })),
    approvedAt: typeof raw.approved_at === "string" ? raw.approved_at : null,
  };
}

function fromResponse(data: RequestResponse): LawyerRequest {
  const status = toRequestStatus(data.status);
  const closed = status === "declined" && Boolean(data.declined_by_system); // SCRUM-550
  return {
    id: data.id,
    niche: data.niche,
    status: closed ? "closed" : status,
    createdAt: data.created_at,
    respondedAt: closed ? null : data.responded_at,
    declineReason: data.decline_reason,
    caseId: data.case_id ?? null,
    summary: fromSnapshot(data.summary),
  };
}

async function callJson(
  path: string,
  token: string | null,
  errors: Record<number, LawyerErrorCode>,
  init: { method?: "GET" | "POST"; body?: unknown } = {},
) {
  let res: Response;
  try {
    res = await fetch(API_URL + path, {
      method: init.method ?? "GET",
      headers: { "Content-Type": "application/json", ...(token ? { Authorization: `Bearer ${token}` } : {}) },
      ...(init.body === undefined ? {} : { body: JSON.stringify(init.body) }),
    });
  } catch {
    throw new LawyerApiError("network");
  }
  if (!res.ok) {
    if (await noticeConsentRequired(res)) throw new LawyerApiError("consent_required");
    throw new LawyerApiError(errors[res.status] ?? "unknown");
  }
  return res.json();
}

const real = {
  async list(token: string | null, status: InboxFilter) {
    const query = status ? `?status=${encodeURIComponent(status)}` : "";
    const data = (await callJson(`/lawyer/requests${query}`, token, {
      401: "unauthorized",
      404: "no_profile",
    })) as RequestResponse[];
    // The server's "declined" includes the ones the platform closed.
    return data.map(fromResponse).filter((r) => status === null || r.status === status);
  },
  async get(id: string, token: string | null) {
    const data = (await callJson(`/lawyer/requests/${encodeURIComponent(id)}`, token, {
      401: "unauthorized",
      // Another lawyer's request looks exactly like a missing one.
      403: "not_found",
      404: "not_found",
    })) as RequestResponse;
    return fromResponse(data);
  },
  async answer(id: string, action: "accept" | "decline", reason: string | null, token: string | null) {
    const data = (await callJson(
      `/lawyer/requests/${encodeURIComponent(id)}/${action}`,
      token,
      { 401: "unauthorized", 403: "not_found", 404: "not_found", 409: "already_answered" },
      { method: "POST", body: action === "decline" ? { reason } : undefined },
    )) as RequestResponse;
    return fromResponse(data);
  },
};

// --- practice mode -------------------------------------------------------------

const delay = () => new Promise((r) => setTimeout(r, 300));

function mockRequest(intake: Intake, request: SentRequest): LawyerRequest {
  return {
    id: request.id,
    niche: intake.fields.niche?.status === "provided" ? intake.fields.niche.value : null,
    status: request.status,
    createdAt: request.createdAt,
    respondedAt: request.respondedAt,
    declineReason: request.declineReason,
    // Practice mode has no cases; the "open case" button goes to the case list.
    caseId: request.status === "accepted" ? `practice-${request.id}` : null,
    summary: {
      fields: { ...emptyFields(), ...intake.fields },
      overview: intake.caseSummary?.overview ?? null,
      citedArticles: intake.caseSummary?.citedArticles ?? [],
      preferredTimes: intake.preferredTimesStructured ?? [],
      approvedAt: intake.approvedAt,
    },
  };
}

const mock = {
  async list(status: InboxFilter) {
    await delay();
    return mockSentRequests()
      .map(({ intake, request }) => mockRequest(intake, request))
      .filter((r) => status === null || r.status === status)
      .sort((a, b) => b.createdAt.localeCompare(a.createdAt));
  },
  async get(id: string) {
    await delay();
    const found = mockSentRequests().find(({ request }) => request.id === id);
    if (!found) throw new LawyerApiError("not_found");
    return mockRequest(found.intake, found.request);
  },
  async answer(id: string, decision: "accepted" | "declined", reason: string | null) {
    await delay();
    const found = mockSentRequests().find(({ request }) => request.id === id);
    if (!found) throw new LawyerApiError("not_found");
    const answered = mockAnswerSentRequest(id, decision, reason);
    if (!answered) throw new LawyerApiError("already_answered");
    return mockRequest(found.intake, answered);
  },
};
