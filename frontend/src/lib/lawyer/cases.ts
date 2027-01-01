/**
 * Lawyer cases API (SCRUM-360, backend SCRUM-359).
 *
 * With NEXT_PUBLIC_API_URL set:
 *
 *   GET   {API}/lawyer/cases               -> this lawyer's cases, newest first
 *   GET   {API}/lawyer/cases/{id}          -> one case (403/404: not found)
 *   PATCH {API}/lawyer/cases/{id}/notes    { notes } -> the case
 *
 * A case is opened when the lawyer accepts a request. It holds the summary
 * the client approved, the lawyer's private notes (the client never sees
 * them), and the client's name and email so the lawyer can reach them.
 *
 * Practice mode: every request accepted in this browser is a case; notes are
 * kept in this browser.
 */

import { isMockMode, mockSentRequests } from "@/lib/intake/api";
import {
  LawyerApiError,
  fromSnapshot,
  type ApprovedSummary,
} from "@/lib/lawyer/api";
import { noticeConsentRequired } from "@/lib/legal/api";

/** Longest notes the page lets a lawyer save. */
export const CASE_NOTES_MAX_LENGTH = 10000;

export type CaseStatus = "open" | "closed";

export interface LawyerCase {
  id: string;
  requestId: string;
  status: CaseStatus;
  niche: string | null;
  summary: ApprovedSummary | null;
  notes: string;
  clientName: string | null;
  clientEmail: string | null;
  createdAt: string;
  updatedAt: string;
}

export const CASE_STATUS_LABELS: Record<CaseStatus, string> = {
  open: "مفتوحة",
  closed: "مغلقة",
};

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

export function listLawyerCases(token: string | null): Promise<LawyerCase[]> {
  return API_URL ? real.list(token) : mock.list();
}

export function getLawyerCase(
  id: string,
  token: string | null,
): Promise<LawyerCase> {
  return API_URL ? real.get(id, token) : mock.get(id);
}

export function saveCaseNotes(
  id: string,
  notes: string,
  token: string | null,
): Promise<LawyerCase> {
  const text = notes.slice(0, CASE_NOTES_MAX_LENGTH);
  return API_URL ? real.saveNotes(id, text, token) : mock.saveNotes(id, text);
}

// --- real backend -------------------------------------------------------------

interface CaseResponse {
  id: string;
  request_id: string;
  status: string;
  summary: Record<string, unknown> | null;
  notes: string | null;
  client_name?: string | null;
  client_email?: string | null;
  created_at: string;
  updated_at: string;
}

function nicheOf(raw: Record<string, unknown> | null): string | null {
  const fields = (raw?.fields ?? {}) as Record<
    string,
    { status?: string; value?: unknown } | undefined
  >;
  const niche = fields.niche;
  return niche?.status === "provided" && typeof niche.value === "string"
    ? niche.value
    : null;
}

function fromResponse(data: CaseResponse): LawyerCase {
  return {
    id: data.id,
    requestId: data.request_id,
    status: data.status === "closed" ? "closed" : "open",
    niche: nicheOf(data.summary),
    summary: fromSnapshot(data.summary),
    notes: data.notes ?? "",
    clientName: data.client_name ?? null,
    clientEmail: data.client_email ?? null,
    createdAt: data.created_at,
    updatedAt: data.updated_at,
  };
}

async function call(
  path: string,
  token: string | null,
  init: { method?: string; body?: unknown } = {},
) {
  let res: Response;
  try {
    res = await fetch(API_URL + path, {
      method: init.method ?? "GET",
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      ...(init.body === undefined ? {} : { body: JSON.stringify(init.body) }),
    });
  } catch {
    throw new LawyerApiError("network");
  }
  if (!res.ok) {
    if (await noticeConsentRequired(res)) throw new LawyerApiError("consent_required");
    const codes: Record<number, LawyerApiError["code"]> = {
      401: "unauthorized",
      // Reading: another lawyer's case looks like a missing one. A refused save
      // doesn't mean the case is gone, so the lawyer keeps their text.
      403: init.method ? "unknown" : "not_found",
      404: path === "/lawyer/cases" ? "no_profile" : "not_found",
    };
    throw new LawyerApiError(codes[res.status] ?? "unknown");
  }
  return res.json();
}

const real = {
  async list(token: string | null) {
    return ((await call("/lawyer/cases", token)) as CaseResponse[]).map(
      fromResponse,
    );
  },
  async get(id: string, token: string | null) {
    return fromResponse(
      (await call(
        `/lawyer/cases/${encodeURIComponent(id)}`,
        token,
      )) as CaseResponse,
    );
  },
  async saveNotes(id: string, notes: string, token: string | null) {
    const data = await call(
      `/lawyer/cases/${encodeURIComponent(id)}/notes`,
      token,
      {
        method: "PATCH",
        body: { notes },
      },
    );
    return fromResponse(data as CaseResponse);
  },
};

// --- practice mode -------------------------------------------------------------

const NOTES_KEY = "tawkeel.mockCaseNotes";
const delay = () => new Promise((r) => setTimeout(r, 300));

function readNotes(): Record<string, { notes: string; updatedAt: string }> {
  try {
    return JSON.parse(window.localStorage.getItem(NOTES_KEY) ?? "{}");
  } catch {
    return {};
  }
}

function mockCases(): LawyerCase[] {
  if (!isMockMode) return [];
  const notes = readNotes();
  return mockSentRequests()
    .filter(({ request }) => request.status === "accepted")
    .map(({ intake, request }) => {
      const id = `practice-${request.id}`;
      const accepted = request.respondedAt ?? request.createdAt;
      return {
        id,
        requestId: request.id,
        status: "open" as const,
        niche:
          intake.fields.niche?.status === "provided"
            ? intake.fields.niche.value
            : null,
        summary: {
          fields: intake.fields,
          overview: intake.caseSummary?.overview ?? null,
          citedArticles: intake.caseSummary?.citedArticles ?? [],
          preferredTimes: intake.preferredTimesStructured ?? [],
          approvedAt: intake.approvedAt,
        } as ApprovedSummary,
        notes: notes[id]?.notes ?? "",
        clientName: "عميل تجريبي",
        clientEmail: null,
        createdAt: accepted,
        updatedAt: notes[id]?.updatedAt ?? accepted,
      };
    })
    .sort((a, b) => b.createdAt.localeCompare(a.createdAt));
}

const mock = {
  async list() {
    await delay();
    return mockCases();
  },
  async get(id: string) {
    await delay();
    const found = mockCases().find((c) => c.id === id);
    if (!found) throw new LawyerApiError("not_found");
    return found;
  },
  async saveNotes(id: string, notes: string) {
    await delay();
    const all = readNotes();
    all[id] = { notes, updatedAt: new Date().toISOString() };
    try {
      window.localStorage.setItem(NOTES_KEY, JSON.stringify(all));
    } catch {
      /* storage unavailable */
    }
    return mock.get(id);
  },
};
