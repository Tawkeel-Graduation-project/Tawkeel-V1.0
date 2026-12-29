/**
 * Lawyer-request intake API (SCRUM-247 / SCRUM-330 / SCRUM-331).
 *
 * When NEXT_PUBLIC_API_URL is set, requests go to the FastAPI backend:
 *
 *   POST {API}/client/intakes   { conversation_id } | { messages: ChatMessage[] }
 *     201 -> Intake (started)   200 -> Intake (already active for this chat)
 *     422 -> the chat has no answer yet / invalid body
 *   GET  {API}/client/intakes/{id}
 *     200 -> Intake             403 / 404
 *   POST {API}/client/intakes/{id}/turns   { content: string | null }
 *     200 -> Intake (with the agent's next question, or complete: true)
 *     409 -> intake already complete / another answer was saved first
 *
 * Summary review and approval (SCRUM-341 screen; endpoints built in SCRUM-342):
 *
 *   PATCH {API}/client/intakes/{id}/summary
 *         { fields: { [field]: string | null }, preferred_times_structured? }
 *     200 -> Intake (edited fields saved; null or "" means "not provided")
 *     409 -> intake not complete yet, or already approved
 *     422 -> unknown field, invalid niche/urgency key, value too long, or
 *            invalid preferred times (same rules as lawyer hours, SCRUM-378)
 *   POST  {API}/client/intakes/{id}/approve
 *         { confirmed: true, fields: {...}, share_summary_version,
 *           preferred_times_structured }
 *     200 -> Intake (approved_at set; nothing may reach a lawyer before this)
 *     409 -> already approved, or `fields` / `preferred_times_structured`
 *            differs from the saved summary
 *            (the client must approve exactly what is stored), or
 *            { detail: { code: "stale_version" } }: the share-summary consent
 *            text changed (SCRUM-558/559)
 *
 * Choosing a lawyer and sending (SCRUM-345 screen; endpoints SCRUM-344/346):
 *
 *   GET  {API}/client/lawyers
 *     200 -> Lawyer[] (verified lawyers only; the screen uses it for names)
 *   GET  {API}/client/intakes/{id}/lawyers   (SCRUM-352/353, screen SCRUM-611)
 *     200 -> { ranking_rule, notes: [{ code, message_ar }], lawyers: [Lawyer +
 *              availability, rating, within_budget, nearest, explanation] }
 *            filtered and ranked by fixed rules, in the order to show;
 *            lawyers who declined this intake are left out
 *     409 -> summary not approved yet
 *   POST {API}/client/intakes/{id}/send   { lawyer_id, share_summary_version }
 *     (each send is its own consent to share; stale text -> 409 stale_version)
 *     201 -> SentRequest (status "sent"; the server copies the APPROVED
 *            summary itself, the browser never sends the summary)
 *     409 -> summary not approved yet; or the latest request is still
 *            waiting / accepted; or this lawyer already declined this intake
 *     404 -> lawyer not found or not verified
 *   Sending again is allowed only after the latest request was declined
 *   (or expired): it creates a NEW request; the old one stays as history.
 *   The intake response carries `request` (latest, null until sent) and
 *   `previous_requests` (earlier declined/expired ones, oldest first).
 *
 * Request status for the client (SCRUM-349 screen; transitions SCRUM-347):
 *
 *   GET {API}/client/requests   (exists today)
 *     200 -> [{ id, lawyer_id, niche, status, created_at,
 *               intake_id?, lawyer_name?, responded_at?, decline_reason? }]
 *   status: sent -> accepted | declined. `request` on the intake response
 *   carries the same status, responded_at and decline_reason.
 *
 * Until chat is saved server-side, the browser sends the transcript; the
 * backend stores it and marks it `client_submitted`. The returned
 * `conversationId` is sent on later clicks so the same intake is reused.
 *
 * Without NEXT_PUBLIC_API_URL a browser-only mock answers instead (demo only).
 */
import type { ChatMessage, Citation } from "@/lib/chat/types";
import { errorCode, noticeConsentRequired } from "@/lib/legal/api";
import { sameSlots, slotErrors, sortSlots, type WeeklySlot } from "@/lib/availability/slots";
import { RATE_LIMIT_MESSAGE_AR } from "@/lib/errors";
import { parseBudget } from "@/lib/matching/budget";
import { explain } from "@/lib/matching/explanation";
import { NOTES_AR, RANKING_RULE_AR, matchLawyers as matchRules, type MatchNoteCode } from "@/lib/matching/rules";
import {
  ALL_FIELDS,
  NICHE_LABELS,
  URGENCY_LABELS,
  type IntakeFieldKey,
  type IntakeFieldStatus,
} from "./fields";
import {
  canChooseAnotherLawyer,
  isAwaitingLawyer,
  toRequestStatus,
  type RequestStatus,
} from "@/lib/requests/status";

export type IntakePhase = "INTAKE" | "SUMMARY_REVIEW" | "APPROVED";

/** Why intake ended (SCRUM-336/337); null while it is still running. */
export type IntakeExitReason = "fields_complete" | "client_finished" | "max_questions" | "abandoned";

/**
 * Sent by the "nothing more to add" button. The backend ends intake on this
 * message (services/intake/agent.py CLIENT_FINISH_TEXT). Keep in sync.
 */
export const CLIENT_FINISH_TEXT = "ليس لدي ما أضيفه.";
export type IntakeContextSource = "server" | "client_submitted";

export interface IntakeContextMessage {
  role: "user" | "assistant";
  content: string;
  citations: Citation[];
}

/** A legal source the assistant cited in the client's chat (copied, never generated). */
export interface CitedArticle {
  sourceName: string | null;
  articleNumber: string | null;
  title: string | null;
}

/** The generated summary around the fields (SCRUM-338); null while intake runs. */
export interface CaseSummary {
  /** "generated" (model pass) or "fallback" (turn-by-turn values only). */
  source: "generated" | "fallback" | null;
  overview: string | null;
  /** Field -> the client's own words supporting its value. */
  evidence: Partial<Record<IntakeFieldKey, string[]>>;
  citedArticles: CitedArticle[];
  /** Fields (and "overview") the client changed during review. */
  clientEdited: string[];
}

/** Why a summary value should be reviewed (SCRUM-339). Client-only. */
export interface SummaryFlag {
  issue: "unsupported_number" | "unsupported_month" | "no_source" | "mismatch";
  /** The number, month or key that didn't match, if any. */
  detail: string | null;
}

export interface IntakeFieldValue {
  status: IntakeFieldStatus;
  value: string | null;
}

export interface IntakeTurn {
  role: "agent" | "client";
  content: string;
  /** For agent turns: the field the question is about. */
  field: IntakeFieldKey | null;
}

export interface Intake {
  id: string;
  kind: "intake";
  status: "pending" | "running" | "awaiting_approval" | "completed" | "failed";
  phase: IntakePhase | null;
  conversationId: string | null;
  contextSource: IntakeContextSource | null;
  contextMessages: IntakeContextMessage[];
  fields: Record<IntakeFieldKey, IntakeFieldValue>;
  turns: IntakeTurn[];
  complete: boolean;
  exitReason: IntakeExitReason | null;
  caseSummary: CaseSummary | null;
  /** Field (or "overview") -> flags from checking it against the client's words. */
  summaryFlags: Partial<Record<IntakeFieldKey | "overview", SummaryFlag[]>>;
  /** When the client approved the summary (SCRUM-341/342); null until then. */
  approvedAt: string | null;
  /** Weekly times that suit the client, Cairo time (SCRUM-378/379); [] if none. */
  preferredTimesStructured: WeeklySlot[];
  /** The latest request sent to a lawyer (SCRUM-345); null until sent. */
  request: SentRequest | null;
  /** Earlier requests for this intake that were declined/expired, oldest first. */
  previousRequests: SentRequest[];
  createdAt: string;
}

/** A verified lawyer the client can send the request to. */
export interface Lawyer {
  id: string;
  fullName: string;
  /** Niche keys, e.g. "labor" (see NICHE_LABELS). */
  niches: string[];
  city: string | null;
  feeMin: number | null;
  feeMax: number | null;
  yearsExperience: number | null;
  bio: string | null;
  /** Admin-verified (SCRUM-551): shows the badge. Only true when the server says so. */
  verified: boolean;
}

/** A lawyer suggested for one intake, in the server's order (SCRUM-611). */
export interface MatchedLawyer extends Lawyer {
  availability: WeeklySlot[];
  /** 1-5, null until the lawyer has a rating. */
  rating: number | null;
  /** Null when the intake has no readable budget. */
  withinBudget: boolean | null;
  /** Shown only because nobody fit the budget. */
  nearest: boolean;
  /** Why this lawyer was suggested: one Arabic line from profile data only. */
  explanation: string;
}

export interface MatchNote {
  code: MatchNoteCode;
  messageAr: string;
}

/** The ranked suggestions for one intake (PRD C7, SCRUM-611). */
export interface LawyerMatches {
  /** How the list is ordered, in Arabic: shown on screen (PRD C7). */
  rankingRule: string;
  /** Why the list is wider or shorter than expected. */
  notes: MatchNote[];
  lawyers: MatchedLawyer[];
}

export interface SentRequest {
  id: string;
  lawyerId: string;
  /** sent → accepted / declined (SCRUM-347). */
  status: RequestStatus;
  createdAt: string;
  /** When the lawyer accepted or declined; null while waiting. */
  respondedAt: string | null;
  /** Optional reason the lawyer gave when declining. */
  declineReason: string | null;
  /** Declined by the platform, not the lawyer: they are no longer available (SCRUM-550). */
  declinedBySystem: boolean;
}

/** One row of the client's "My requests" page (SCRUM-349). */
export interface ClientRequest {
  id: string;
  /** The request page (/client/requests/{intakeId}); null for requests made before intakes existed. */
  intakeId: string | null;
  lawyerId: string;
  lawyerName: string | null;
  niche: string | null;
  status: RequestStatus;
  createdAt: string;
  respondedAt: string | null;
  declineReason: string | null;
  declinedBySystem: boolean;
}

/**
 * The summary as the client edits and approves it: one value per field plus
 * the overview paragraph (SCRUM-338); null = not provided.
 */
export type IntakeSummaryValues = Record<IntakeFieldKey, string | null> & { overview: string | null };

/** Every key the client reviews and approves, overview first. */
export const REVIEW_KEYS: (keyof IntakeSummaryValues)[] = ["overview", ...ALL_FIELDS];

/** Longest overview paragraph (services/intake/case_summary.py OVERVIEW_MAX_CHARS). */
export const OVERVIEW_MAX_LENGTH = 1200;

/** Longest value the client may type for one field (the backend enforces it too). */
export const SUMMARY_MAX_LENGTH: Record<IntakeFieldKey, number> = {
  facts: 4000,
  niche: 64,
  parties: 1000,
  key_dates: 1000,
  urgency: 64,
  city: 200,
  budget: 200,
  documents: 1000,
  deadlines: 1000,
  preferred_times: 500,
};

export type IntakeErrorCode =
  | "no_answer"
  | "invalid_summary"
  | "lawyer_unavailable"
  | "unauthorized"
  | "forbidden"
  | "not_found"
  | "conflict"
  | "stale_consent"
  | "consent_required"
  | "service"
  | "network"
  | "unknown";

export class IntakeError extends Error {
  /**
   * `messageAr`: the backend's own Arabic message (SCRUM-527), e.g. for
   * 503 budget_exceeded / 429 user_limit_reached on start and turns.
   */
  constructor(
    public code: IntakeErrorCode,
    public messageAr?: string,
    /** False when trying again can't help (e.g. the budget is used up). */
    public retryable?: boolean,
  ) {
    super(code);
  }
}

export interface StartIntakeInput {
  token: string | null;
  /** Set after the first successful start, so later clicks reuse the intake. */
  conversationId?: string | null;
  messages: ChatMessage[];
}

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

/** Only finished, non-empty questions and answers are carried over. */
export function carriedOverMessages(messages: ChatMessage[]): IntakeContextMessage[] {
  return messages
    .filter((m) => m.status !== "error" && m.status !== "streaming")
    .map((m) => ({
      role: m.role,
      content:
        m.content.trim() || (m.claims ?? []).map((c) => c.text).join("\n").trim(),
      citations: m.citations ?? [],
    }))
    .filter((m) => m.content.length > 0);
}

export function startIntake(input: StartIntakeInput): Promise<Intake> {
  return API_URL ? real.start(input) : mock.start(input);
}

export function getIntake(id: string, token: string | null): Promise<Intake> {
  return API_URL ? real.get(id, token) : mock.get(id);
}

/** Open the intake (`content: null`) or answer the agent's last question. */
export function takeIntakeTurn(id: string, content: string | null, token: string | null): Promise<Intake> {
  return API_URL ? real.turn(id, content, token) : mock.turn(id, content);
}

/** Save the client's edits to the summary. Only possible before approval. */
export function updateIntakeSummary(
  id: string,
  fields: Partial<IntakeSummaryValues>,
  token: string | null,
  /** Replaces the stored weekly times; leave out to keep them. */
  preferredTimes?: WeeklySlot[],
): Promise<Intake> {
  return API_URL
    ? real.updateSummary(id, fields, preferredTimes, token)
    : mock.updateSummary(id, fields, preferredTimes);
}

/**
 * Approve the summary exactly as the client sees it. `fields` and
 * `preferredTimes` are sent so the backend can refuse (409) if the stored
 * summary changed in the meantime.
 * `shareSummaryVersion` is the share-summary consent text the client accepted.
 */
export function approveIntakeSummary(
  id: string,
  fields: IntakeSummaryValues,
  preferredTimes: WeeklySlot[],
  shareSummaryVersion: string,
  token: string | null,
): Promise<Intake> {
  return API_URL
    ? real.approve(id, fields, preferredTimes, shareSummaryVersion, token)
    : mock.approve(id, fields, preferredTimes);
}

/** Verified lawyers the client can choose from (January: the seeded list). */
export function listLawyers(token: string | null): Promise<Lawyer[]> {
  return API_URL ? real.lawyers(token) : mock.lawyers();
}

/**
 * The lawyers suggested for an approved intake, filtered and ranked by fixed
 * rules (SCRUM-611). Show them in this order: the server ranks them.
 * Practice mode runs the same rules in the browser (lib/matching).
 */
export function matchIntakeLawyers(id: string, token: string | null): Promise<LawyerMatches> {
  return API_URL ? real.matches(id, token) : mock.matches(id);
}

/**
 * Send the approved summary to one lawyer. Only the ids are sent: the server
 * attaches the summary the client approved, so nothing unapproved can leak.
 */
export function sendIntakeToLawyer(
  id: string,
  lawyerId: string,
  shareSummaryVersion: string,
  token: string | null,
): Promise<Intake> {
  return API_URL ? real.send(id, lawyerId, shareSummaryVersion, token) : mock.send(id, lawyerId);
}

/**
 * Lawyers who already declined this intake: they are not offered again. A
 * platform decline doesn't count: that lawyer may be chosen once verified again.
 */
export function declinedLawyerIds(intake: Intake): string[] {
  return [...intake.previousRequests, ...(intake.request ? [intake.request] : [])]
    .filter((r) => r.status === "declined" && !r.declinedBySystem)
    .map((r) => r.lawyerId);
}

/** All requests the client has sent, newest first (SCRUM-349). */
export function listClientRequests(token: string | null): Promise<ClientRequest[]> {
  return API_URL ? real.requests(token) : mock.requests();
}

/** True when there is no backend: the browser-only practice mode. */
export const isMockMode = !API_URL;

/** The current summary values of an intake (null for missing / not provided). */
export function summaryValues(intake: Intake): IntakeSummaryValues {
  return Object.fromEntries(
    [
      ...ALL_FIELDS.map((f) => [f, intake.fields[f]?.status === "provided" ? intake.fields[f].value : null]),
      ["overview", intake.caseSummary?.overview ?? null],
    ],
  ) as IntakeSummaryValues;
}

/** Longest value for any reviewed key. */
export function reviewMaxLength(key: keyof IntakeSummaryValues): number {
  return key === "overview" ? OVERVIEW_MAX_LENGTH : SUMMARY_MAX_LENGTH[key];
}

/** Trim, and turn empty text into null ("not provided"). */
export function normalizeSummaryValue(value: string | null | undefined): string | null {
  const trimmed = (value ?? "").trim();
  return trimmed.length > 0 ? trimmed : null;
}

// --- real backend -----------------------------------------------------------
interface IntakeResponse {
  id: string;
  kind: "intake";
  status: Intake["status"];
  phase: IntakePhase | null;
  conversation_id: string | null;
  context_source: IntakeContextSource | null;
  context_messages: IntakeContextMessage[];
  fields: Record<IntakeFieldKey, IntakeFieldValue>;
  turns: IntakeTurn[];
  complete: boolean;
  /** Added by SCRUM-336; treated as null while the backend doesn't send it. */
  exit_reason?: IntakeExitReason | null;
  /** Added by SCRUM-338; treated as null while the backend doesn't send it. */
  case_summary?: CaseSummaryResponse | null;
  /** Added by SCRUM-339; treated as {} while the backend doesn't send it. */
  summary_flags?: Intake["summaryFlags"] | null;
  /** Added by SCRUM-342; treated as null while the backend doesn't send it. */
  approved_at?: string | null;
  /** Added by SCRUM-378; treated as [] while the backend doesn't send it. */
  preferred_times_structured?: WeeklySlot[] | null;
  /** Added by SCRUM-344; treated as null while the backend doesn't send it. */
  request?: SentRequestResponse | null;
  /** Added with "choose another lawyer"; treated as [] while the backend doesn't send it. */
  previous_requests?: SentRequestResponse[] | null;
  created_at: string;
}

interface CaseSummaryResponse {
  source: CaseSummary["source"];
  overview: string | null;
  evidence: CaseSummary["evidence"];
  cited_articles: { source_name: string | null; article_number: string | null; title: string | null }[];
  client_edited: string[];
}

function fromCaseSummary(data: CaseSummaryResponse): CaseSummary {
  return {
    source: data.source,
    overview: data.overview,
    evidence: data.evidence ?? {},
    citedArticles: (data.cited_articles ?? []).map((a) => ({
      sourceName: a.source_name,
      articleNumber: a.article_number,
      title: a.title,
    })),
    clientEdited: data.client_edited ?? [],
  };
}

interface SentRequestResponse {
  id: string;
  lawyer_id: string;
  status: string;
  created_at: string;
  /** Added by SCRUM-347; treated as null while the backend doesn't send them. */
  responded_at?: string | null;
  decline_reason?: string | null;
  declined_by_system?: boolean;
}

/** GET /client/requests row (exists today; the optional fields come with SCRUM-347/349). */
interface ClientRequestResponse extends SentRequestResponse {
  niche: string | null;
  intake_id?: string | null;
  lawyer_name?: string | null;
}

function fromClientRequest(data: ClientRequestResponse): ClientRequest {
  return {
    ...fromRequest(data),
    intakeId: data.intake_id ?? null,
    lawyerName: data.lawyer_name ?? null,
    niche: data.niche,
  };
}

interface LawyerResponse {
  id: string;
  full_name: string;
  niches: string[] | null;
  city: string | null;
  fee_min: number | null;
  fee_max: number | null;
  years_experience: number | null;
  bio: string | null;
  verified?: boolean;
}

interface LawyerMatchesResponse {
  ranking_rule: string;
  notes: { code: MatchNoteCode; message_ar: string }[];
  lawyers: (LawyerResponse & {
    availability?: WeeklySlot[] | null;
    rating: number | null;
    within_budget: boolean | null;
    nearest: boolean;
    explanation: string;
  })[];
}

/** Exported for tests. */
export function fromMatches(data: LawyerMatchesResponse): LawyerMatches {
  return {
    rankingRule: data.ranking_rule,
    notes: data.notes.map((n) => ({ code: n.code, messageAr: n.message_ar })),
    lawyers: data.lawyers.map((l) => ({
      ...fromLawyer(l),
      availability: l.availability ?? [],
      rating: l.rating,
      withinBudget: l.within_budget,
      nearest: l.nearest,
      explanation: l.explanation,
    })),
  };
}

function fromRequest(data: SentRequestResponse): SentRequest {
  return {
    id: data.id,
    lawyerId: data.lawyer_id,
    status: toRequestStatus(data.status),
    createdAt: data.created_at,
    respondedAt: data.responded_at ?? null,
    declineReason: data.decline_reason ?? null,
    declinedBySystem: data.declined_by_system ?? false,
  };
}

function fromLawyer(data: LawyerResponse): Lawyer {
  return {
    id: data.id,
    fullName: data.full_name,
    niches: data.niches ?? [],
    city: data.city,
    feeMin: data.fee_min,
    feeMax: data.fee_max,
    yearsExperience: data.years_experience,
    bio: data.bio,
    verified: data.verified === true,
  };
}

function fromResponse(data: IntakeResponse): Intake {
  return {
    id: data.id,
    kind: data.kind,
    status: data.status,
    phase: data.phase,
    conversationId: data.conversation_id,
    contextSource: data.context_source,
    contextMessages: data.context_messages,
    fields: data.fields,
    turns: data.turns,
    complete: data.complete,
    exitReason: data.exit_reason ?? null,
    caseSummary: data.case_summary ? fromCaseSummary(data.case_summary) : null,
    summaryFlags: data.summary_flags ?? {},
    approvedAt: data.approved_at ?? null,
    preferredTimesStructured: (data.preferred_times_structured ?? []).map(({ weekday, start, end }) => ({
      weekday,
      start,
      end,
    })),
    request: data.request ? fromRequest(data.request) : null,
    previousRequests: (data.previous_requests ?? []).map(fromRequest),
    createdAt: data.created_at,
  };
}

const statusErrors: Record<number, IntakeErrorCode> = {
  401: "unauthorized",
  // Backend convention: another client's intake/request returns 403. Show it
  // exactly like 404, so the page never confirms that the item exists.
  403: "not_found",
  404: "not_found",
  409: "conflict",
  422: "no_answer",
};

/** For the summary endpoints a 422 means the edited values were rejected. */
const summaryStatusErrors: Record<number, IntakeErrorCode> = {
  ...statusErrors,
  422: "invalid_summary",
};

/** For sending, a 404 means the chosen lawyer is gone or not verified. */
const sendStatusErrors: Record<number, IntakeErrorCode> = {
  ...statusErrors,
  404: "lawyer_unavailable",
};

async function call(
  path: string,
  token: string | null,
  init?: RequestInit,
  errors: Record<number, IntakeErrorCode> = statusErrors,
): Promise<Intake> {
  return fromResponse((await callJson(path, token, init, errors)) as IntakeResponse);
}

async function callJson(
  path: string,
  token: string | null,
  init?: RequestInit,
  errors: Record<number, IntakeErrorCode> = statusErrors,
): Promise<unknown> {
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
    throw new IntakeError("network");
  }
  if (!res.ok) {
    if (await noticeConsentRequired(res)) throw new IntakeError("consent_required");
    if ((await errorCode(res)) === "stale_version") throw new IntakeError("stale_consent");
    const explained = await serviceDetail(res);
    if (explained) throw new IntakeError("service", explained.messageAr, explained.retryable);
    if (res.status === 429) throw new IntakeError("service", RATE_LIMIT_MESSAGE_AR, true);
    throw new IntakeError(errors[res.status] ?? "unknown");
  }
  return res.json();
}

const real = {
  start({ token, conversationId, messages }: StartIntakeInput) {
    const body = conversationId
      ? { conversation_id: conversationId }
      : { messages: carriedOverMessages(messages) };
    return call("/client/intakes", token, { method: "POST", body: JSON.stringify(body) });
  },
  get(id: string, token: string | null) {
    return call(`/client/intakes/${encodeURIComponent(id)}`, token);
  },
  turn(id: string, content: string | null, token: string | null) {
    return call(`/client/intakes/${encodeURIComponent(id)}/turns`, token, {
      method: "POST",
      body: JSON.stringify({ content }),
    });
  },
  updateSummary(
    id: string,
    fields: Partial<IntakeSummaryValues>,
    preferredTimes: WeeklySlot[] | undefined,
    token: string | null,
  ) {
    const body = preferredTimes === undefined ? { fields } : { fields, preferred_times_structured: preferredTimes };
    return call(
      `/client/intakes/${encodeURIComponent(id)}/summary`,
      token,
      { method: "PATCH", body: JSON.stringify(body) },
      summaryStatusErrors,
    );
  },
  approve(
    id: string,
    fields: IntakeSummaryValues,
    preferredTimes: WeeklySlot[],
    shareSummaryVersion: string,
    token: string | null,
  ) {
    return call(
      `/client/intakes/${encodeURIComponent(id)}/approve`,
      token,
      {
        method: "POST",
        body: JSON.stringify({
          confirmed: true,
          fields,
          share_summary_version: shareSummaryVersion,
          preferred_times_structured: preferredTimes,
        }),
      },
      summaryStatusErrors,
    );
  },
  async lawyers(token: string | null) {
    const data = (await callJson("/client/lawyers", token)) as LawyerResponse[];
    return data.map(fromLawyer);
  },
  async matches(id: string, token: string | null) {
    const data = await callJson(`/client/intakes/${encodeURIComponent(id)}/lawyers`, token);
    return fromMatches(data as LawyerMatchesResponse);
  },
  async send(id: string, lawyerId: string, shareSummaryVersion: string, token: string | null) {
    await callJson(
      `/client/intakes/${encodeURIComponent(id)}/send`,
      token,
      {
        method: "POST",
        body: JSON.stringify({ lawyer_id: lawyerId, share_summary_version: shareSummaryVersion }),
      },
      sendStatusErrors,
    );
    // Re-read the intake so the page shows the request exactly as stored.
    return real.get(id, token);
  },
  async requests(token: string | null) {
    const data = (await callJson("/client/requests", token)) as ClientRequestResponse[];
    return newestFirst(data.map(fromClientRequest));
  },
};

/** `message_ar` and `retryable` inside a FastAPI `{ detail: {...} }` body, if any. Exported for tests. */
export async function serviceDetail(res: Response): Promise<{ messageAr: string; retryable?: boolean } | null> {
  try {
    const body = (await res.clone().json()) as { detail?: { message_ar?: unknown; retryable?: unknown } };
    const message = body?.detail?.message_ar;
    if (typeof message !== "string" || !message.trim()) return null;
    const retryable = body?.detail?.retryable;
    return { messageAr: message, retryable: typeof retryable === "boolean" ? retryable : undefined };
  } catch {
    return null;
  }
}

function newestFirst(requests: ClientRequest[]): ClientRequest[] {
  return [...requests].sort((a, b) => b.createdAt.localeCompare(a.createdAt));
}

// --- browser-only mock --------------------------------------------------------
const MOCK_KEY = "tawkeel.mockIntakes";

function readAll(): Intake[] {
  try {
    return JSON.parse(window.localStorage.getItem(MOCK_KEY) ?? "[]") as Intake[];
  } catch {
    return [];
  }
}

function writeAll(intakes: Intake[]) {
  try {
    window.localStorage.setItem(MOCK_KEY, JSON.stringify(intakes));
  } catch {
    /* storage unavailable — the intake lasts for this page only */
  }
}

const delay = () => new Promise((r) => setTimeout(r, 500));

const mock = {
  async start({ conversationId, messages }: StartIntakeInput): Promise<Intake> {
    await delay();
    const all = readAll();
    if (conversationId) {
      const existing = all.find(
        (i) => i.conversationId === conversationId && i.status !== "completed" && i.status !== "failed",
      );
      if (existing) return existing;
    }
    const context = carriedOverMessages(messages);
    if (!context.some((m) => m.role === "assistant")) throw new IntakeError("no_answer");
    const intake: Intake = {
      id: crypto.randomUUID(),
      kind: "intake",
      status: "running",
      phase: "INTAKE",
      conversationId: conversationId ?? crypto.randomUUID(),
      contextSource: "client_submitted",
      contextMessages: context,
      fields: emptyFields(),
      turns: [],
      complete: false,
      exitReason: null,
      caseSummary: null,
      summaryFlags: {},
      approvedAt: null,
      preferredTimesStructured: [],
      request: null,
      previousRequests: [],
      createdAt: new Date().toISOString(),
    };
    writeAll([...all, intake]);
    return intake;
  },

  async get(id: string): Promise<Intake> {
    await delay();
    const intake = readAll().find((i) => i.id === id);
    if (!intake) throw new IntakeError("not_found");
    return withIntakeDefaults(intake);
  },

  /** Template-only stand-in for the backend agent (no model in the browser). */
  async turn(id: string, content: string | null): Promise<Intake> {
    await delay();
    const all = readAll();
    const index = all.findIndex((i) => i.id === id);
    if (index < 0) throw new IntakeError("not_found");
    const intake = withIntakeDefaults(all[index]);
    if (intake.complete) throw new IntakeError("conflict");
    if ((content === null) !== (intake.turns.length === 0)) throw new IntakeError("conflict");

    const finishing = content !== null && content.trim() === CLIENT_FINISH_TEXT;
    if (content === null) {
      // Like the real agent's opening turn: pre-fill from the client's own
      // chat messages (never the assistant's answers).
      const said = intake.contextMessages
        .filter((m) => m.role === "user")
        .map((m) => m.content.trim())
        .filter(Boolean)
        .join("\n");
      if (said) {
        intake.fields.facts = { status: "provided", value: said.slice(0, SUMMARY_MAX_LENGTH.facts) };
        const niche = mockNiche(said);
        if (niche) intake.fields.niche = { status: "provided", value: niche };
      }
    }
    if (content !== null) {
      intake.turns.push({ role: "client", content, field: null });
      const target = [...intake.turns].reverse().find((t) => t.role === "agent")?.field;
      if (!finishing && target && intake.fields[target].status === "missing") {
        intake.fields[target] = mockAnswer(target, content);
      }
    }

    // The case type is never asked: it is inferred from what the client says.
    const next = ALL_FIELDS.find(
      (f): f is Exclude<IntakeFieldKey, "niche"> => f !== "niche" && intake.fields[f].status === "missing",
    );
    // Simplified SCRUM-336 rule: finishing is honored once facts are not missing.
    const clientFinished = finishing && intake.fields.facts.status !== "missing";
    if (!next || clientFinished) {
      for (const f of ALL_FIELDS) {
        if (intake.fields[f].status === "missing") intake.fields[f] = { status: "not_provided", value: null };
      }
      intake.complete = true;
      intake.exitReason = next ? "client_finished" : "fields_complete";
      // No model in the browser: the turn-by-turn values, plus the chat's citations.
      intake.caseSummary = mockCaseSummary(intake);
      intake.turns.push({ role: "agent", content: MOCK_CLOSING, field: null });
    } else {
      const question = MOCK_QUESTIONS[next];
      intake.turns.push({
        role: "agent",
        content: content === null ? `${MOCK_OPENING}\n${question}` : question,
        field: next,
      });
    }
    all[index] = intake;
    writeAll(all);
    return intake;
  },

  /** Mirrors the rules SCRUM-342 enforces on the server. */
  async updateSummary(
    id: string,
    fields: Partial<IntakeSummaryValues>,
    preferredTimes?: WeeklySlot[],
  ): Promise<Intake> {
    await delay();
    const all = readAll();
    const index = all.findIndex((i) => i.id === id);
    if (index < 0) throw new IntakeError("not_found");
    const intake = withIntakeDefaults(all[index]);
    if (!intake.complete || intake.approvedAt) throw new IntakeError("conflict");

    for (const [key, raw] of Object.entries(fields)) {
      if (key === "overview") {
        const value = normalizeSummaryValue(raw);
        if (value && value.length > OVERVIEW_MAX_LENGTH) throw new IntakeError("invalid_summary");
        const summary = intake.caseSummary ?? mockCaseSummary(intake);
        intake.caseSummary = { ...summary, overview: value, clientEdited: [...new Set([...summary.clientEdited, key])] };
        continue;
      }
      if (!ALL_FIELDS.includes(key as IntakeFieldKey)) throw new IntakeError("invalid_summary");
      const field = key as IntakeFieldKey;
      const value = normalizeSummaryValue(raw);
      if (value && value.length > SUMMARY_MAX_LENGTH[field]) throw new IntakeError("invalid_summary");
      if (field === "niche" && value && !(value in NICHE_LABELS)) throw new IntakeError("invalid_summary");
      if (field === "urgency" && value && !(value in URGENCY_LABELS)) throw new IntakeError("invalid_summary");
      intake.fields[field] = value ? { status: "provided", value } : { status: "not_provided", value: null };
    }
    if (preferredTimes !== undefined) {
      const problems = slotErrors(preferredTimes);
      if (Object.keys(problems.byDay).length > 0 || problems.total) throw new IntakeError("invalid_summary");
      intake.preferredTimesStructured = sortSlots(preferredTimes);
    }
    all[index] = intake;
    writeAll(all);
    return intake;
  },

  async approve(id: string, fields: IntakeSummaryValues, preferredTimes: WeeklySlot[]): Promise<Intake> {
    await delay();
    const all = readAll();
    const index = all.findIndex((i) => i.id === id);
    if (index < 0) throw new IntakeError("not_found");
    const intake = withIntakeDefaults(all[index]);
    if (!intake.complete || intake.approvedAt) throw new IntakeError("conflict");
    const stored = summaryValues(intake);
    if (REVIEW_KEYS.some((f) => normalizeSummaryValue(fields[f]) !== stored[f])) {
      throw new IntakeError("conflict");
    }
    if (!sameSlots(preferredTimes, intake.preferredTimesStructured)) throw new IntakeError("conflict");
    intake.status = "completed";
    intake.approvedAt = new Date().toISOString();
    all[index] = intake;
    writeAll(all);
    return intake;
  },

  async lawyers(): Promise<Lawyer[]> {
    await delay();
    return MOCK_LAWYERS.map(toLawyer);
  },

  /** The same rules as the server (lib/matching), on the approved summary. */
  async matches(id: string): Promise<LawyerMatches> {
    await delay();
    const intake = readAll().find((i) => i.id === id);
    if (!intake) throw new IntakeError("not_found");
    const approved = withIntakeDefaults(intake);
    if (!approved.approvedAt) throw new IntakeError("conflict");
    const values = summaryValues(approved);
    const declined = declinedLawyerIds(approved);
    const result = matchRules(
      MOCK_LAWYERS.filter((l) => !declined.includes(l.id)).map((l) => ({ ...l, slots: l.availability })),
      { niche: values.niche, budgetMax: parseBudget(values.budget) },
      new Date(),
    );
    return {
      rankingRule: RANKING_RULE_AR,
      notes: result.notes.map((code) => ({ code, messageAr: NOTES_AR[code] })),
      lawyers: result.matches.map((m) => ({
        ...toLawyer(m.candidate),
        availability: m.candidate.availability,
        rating: m.candidate.rating,
        withinBudget: m.withinBudget,
        nearest: m.nearest,
        explanation: explain(m, values.niche),
      })),
    };
  },

  async send(id: string, lawyerId: string): Promise<Intake> {
    await delay();
    const all = readAll();
    const index = all.findIndex((i) => i.id === id);
    if (index < 0) throw new IntakeError("not_found");
    const intake = withIntakeDefaults(all[index]);
    // Nothing reaches a lawyer before approval. A second send is only allowed
    // after the latest lawyer declined, and never to a lawyer who declined it.
    if (!intake.approvedAt) throw new IntakeError("conflict");
    if (intake.request && !canChooseAnotherLawyer(intake.request.status)) throw new IntakeError("conflict");
    if (declinedLawyerIds(intake).includes(lawyerId)) throw new IntakeError("conflict");
    if (!MOCK_LAWYERS.some((l) => l.id === lawyerId)) throw new IntakeError("lawyer_unavailable");
    if (intake.request) intake.previousRequests = [...intake.previousRequests, intake.request];
    intake.request = {
      id: crypto.randomUUID(),
      lawyerId,
      status: "sent",
      createdAt: new Date().toISOString(),
      respondedAt: null,
      declineReason: null,
      declinedBySystem: false,
    };
    all[index] = intake;
    writeAll(all);
    return intake;
  },

  async requests(): Promise<ClientRequest[]> {
    await delay();
    return newestFirst(
      readAll()
        .map(withIntakeDefaults)
        .flatMap((i) => [...i.previousRequests, ...(i.request ? [i.request] : [])].map((r) => mockClientRequest(i, r))),
    );
  },

  async respond(requestId: string, decision: "accepted" | "declined", reason?: string): Promise<ClientRequest> {
    await delay();
    const all = readAll();
    const index = all.findIndex((i) => i.request?.id === requestId);
    if (index < 0) throw new IntakeError("not_found");
    const intake = withIntakeDefaults(all[index]);
    const request = intake.request!;
    if (!isAwaitingLawyer(request.status)) throw new IntakeError("conflict");
    intake.request = {
      ...request,
      status: decision,
      respondedAt: new Date().toISOString(),
      declineReason: decision === "declined" ? (reason?.trim() || null) : null,
    };
    all[index] = intake;
    writeAll(all);
    return mockClientRequest(intake, intake.request);
  },
};

function mockClientRequest(intake: Intake, request: SentRequest): ClientRequest {
  return {
    ...request,
    intakeId: intake.id,
    lawyerName: MOCK_LAWYERS.find((l) => l.id === request.lawyerId)?.fullName ?? null,
    niche: intake.fields.niche?.status === "provided" ? intake.fields.niche.value : null,
  };
}

/** Practice lawyers: Arabic names and cities, ratings and weekly slots. */
type MockLawyer = Lawyer & { rating: number | null; availability: WeeklySlot[] };

const MOCK_LAWYERS: MockLawyer[] = [
  {
    id: "00000000-0000-4000-8000-000000000001",
    fullName: "منال أنور",
    niches: ["labor", "civil"],
    city: "القاهرة",
    feeMin: 300,
    feeMax: 600,
    yearsExperience: 8,
    bio: "قضايا العمل والمنازعات المدنية.",
    verified: true,
    rating: 4.6,
    availability: [
      { weekday: 0, start: "10:00", end: "14:00" },
      { weekday: 2, start: "10:00", end: "14:00" },
    ],
  },
  {
    id: "00000000-0000-4000-8000-000000000002",
    fullName: "إسراء علاء",
    niches: ["personal_status"],
    city: "طنطا",
    feeMin: 200,
    feeMax: 400,
    yearsExperience: 5,
    bio: "قضايا الأسرة والأحوال الشخصية.",
    verified: true,
    rating: 4.8,
    availability: [{ weekday: 6, start: "17:00", end: "20:00" }],
  },
  {
    id: "00000000-0000-4000-8000-000000000003",
    fullName: "نورا شوشة",
    niches: ["commercial", "real_estate"],
    city: "الإسكندرية",
    feeMin: 800,
    feeMax: 1500,
    yearsExperience: 15,
    bio: "العقود التجارية والعقارات.",
    verified: true,
    rating: 4.9,
    availability: [{ weekday: 1, start: "12:00", end: "16:00" }],
  },
  {
    id: "00000000-0000-4000-8000-000000000004",
    fullName: "محمود الجندي",
    niches: ["labor", "criminal"],
    city: "المنصورة",
    feeMin: 1000,
    feeMax: 2500,
    yearsExperience: 12,
    bio: "قضايا العمل والقضايا الجنائية.",
    verified: true,
    rating: 4.6,
    availability: [{ weekday: 3, start: "09:00", end: "13:00" }],
  },
  {
    id: "00000000-0000-4000-8000-000000000005",
    fullName: "مصطفى الجمال",
    niches: ["labor", "administrative"],
    city: "الجيزة",
    feeMin: 250,
    feeMax: 500,
    yearsExperience: 2,
    bio: "قضايا العمل والقضايا الإدارية.",
    verified: true,
    rating: null,
    availability: [{ weekday: 5, start: "11:00", end: "15:00" }],
  },
];

function toLawyer(l: Lawyer): Lawyer {
  return {
    id: l.id,
    fullName: l.fullName,
    niches: l.niches,
    city: l.city,
    feeMin: l.feeMin,
    feeMax: l.feeMax,
    yearsExperience: l.yearsExperience,
    bio: l.bio,
    verified: l.verified,
  };
}

function emptyFields(): Record<IntakeFieldKey, IntakeFieldValue> {
  return Object.fromEntries(ALL_FIELDS.map((f) => [f, { status: "missing", value: null }])) as Record<
    IntakeFieldKey,
    IntakeFieldValue
  >;
}

/** Intakes saved by an older mock may lack the agent fields. */
function withIntakeDefaults(intake: Intake): Intake {
  return {
    ...intake,
    fields: { ...emptyFields(), ...(intake.fields ?? {}) },
    turns: [...(intake.turns ?? [])],
    complete: Boolean(intake.complete),
    exitReason: intake.exitReason ?? null,
    caseSummary: intake.caseSummary ?? null,
    summaryFlags: intake.summaryFlags ?? {},
    approvedAt: intake.approvedAt ?? null,
    preferredTimesStructured: intake.preferredTimesStructured ?? [],
    // Requests saved by earlier mocks lack the newer fields.
    request: intake.request ? withRequestDefaults(intake.request) : null,
    previousRequests: (intake.previousRequests ?? []).map(withRequestDefaults),
  };
}

function withRequestDefaults(request: SentRequest): SentRequest {
  return {
    ...request,
    status: toRequestStatus(request.status),
    respondedAt: request.respondedAt ?? null,
    declineReason: request.declineReason ?? null,
    declinedBySystem: request.declinedBySystem ?? false,
  };
}

function mockCaseSummary(intake: Intake): CaseSummary {
  const seen = new Set<string>();
  const citedArticles: CitedArticle[] = [];
  for (const m of intake.contextMessages) {
    if (m.role !== "assistant") continue;
    for (const c of m.citations ?? []) {
      const key = `${c.sourceName}|${c.articleNumber ?? c.title ?? ""}`;
      if (seen.has(key)) continue;
      seen.add(key);
      citedArticles.push({ sourceName: c.sourceName ?? null, articleNumber: c.articleNumber ?? null, title: c.title ?? null });
    }
  }
  return { source: "fallback", overview: null, evidence: {}, citedArticles: citedArticles.slice(0, 10), clientEdited: [] };
}

// Mirrors services/intake/agent.py and fields.py (SCRUM-457 redesign): the code
// asks fixed, plain questions; the case type is never asked. Keep in sync.
const MOCK_OPENING = "أهلاً بيك. هسألك كام سؤال قصير عشان أجهّز طلبك للمحامي.";
const MOCK_CLOSING =
  "شكراً لك، اكتملت المعلومات المطلوبة. الخطوة التالية: مراجعة ملخص طلبك قبل إرساله لأي محامٍ.";
const MOCK_QUESTIONS: Record<Exclude<IntakeFieldKey, "niche">, string> = {
  facts: "احكيلي باختصار إيه اللي حصل؟",
  parties: "مين الطرف التاني في المشكلة، وإيه علاقتك بيه؟ (مثلاً: صاحب الشغل، صاحب البيت، الزوج أو الزوجة)",
  key_dates: "إمتى حصل ده تقريباً؟ مش لازم تاريخ بالظبط، «من أسبوع» مثلاً تكفي.",
  urgency: "الموضوع مستعجل؟ يعني في حاجة لازم تتعمل خلال أيام، ولا خلال أسابيع، ولا مش مستعجل؟",
  city: "المشكلة دي في أنهي مدينة أو محافظة؟",
  budget: "تقدر تدفع للمحامي في حدود كام تقريباً؟ ولو مش متأكد قول «مش عارف».",
  documents: "معاك أي ورق يخص المشكلة؟ (عقد، إيصالات، محضر…) ولو مفيش قول «مفيش».",
  deadlines: "في جلسة أو ميعاد قانوني قريب لازم نلحقه؟ ولو مفيش قول «مفيش».",
  preferred_times: "إيه الأيام والأوقات اللي تناسبك تقابل فيها المحامي؟",
};

const MOCK_DECLINE = /(مش عارف|معرفش|لا ?أعرف|لا ?اعرف|مش متأكد|غير متأكد|مش فاكر|تخطي|skip)/i;

/**
 * Practice-mode stand-in for the agent's niche classification: a label the
 * client typed, or a few everyday words per niche. The real agent (backend,
 * with a model) understands free text; this only keeps the demo sensible.
 */
const MOCK_NICHE_WORDS: [string, RegExp][] = [
  ["personal_status", /(طلاق|خلع|حضان|نفقة|نفقه|زواج|جواز|متجوز|مراتي|مرات|جوزي|رؤية|العيال|الأولاد|الاولاد|ميراث|ورث)/],
  ["labor", /(رفد|فصل|اترفدت|مرتب|راتب|صاحب الشغل|صاحب العمل|شغلي|تأمينات|مكافأة نهاية)/],
  ["real_estate", /(إيجار|ايجار|شقة|شقه|عقار|المالك|صاحب البيت|طرد|إخلاء|اخلاء|أرض|ارض)/],
  ["economic", /(شيك|شيكات|نصب على النت|ابتزاز|هاكر|اختراق)/],
  ["criminal", /(سرق|ضرب|اعتداء|قسم|محضر|بلاغ|قبض|حبس|نيابة|تهديد)/],
  ["commercial", /(شركة|شركه|شريك|تجاري|بضاعة|بضاعه|فاتورة|توريد)/],
  ["tax_customs", /(ضريبة|ضرايب|ضرائب|جمارك|جمرك)/],
  ["administrative", /(حكومة|حكومي|موظف حكومي|مجلس الدولة|قرار إداري|ترخيص)/],
  ["intellectual_property", /(علامة تجارية|براءة|حقوق نشر|تقليد منتج)/],
];

function mockNiche(text: string): string | null {
  const label = Object.entries(NICHE_LABELS).find(
    ([k, l]) => k !== "unsure" && text.includes(l.split(" (")[0]),
  );
  if (label) return label[0];
  return MOCK_NICHE_WORDS.find(([, words]) => words.test(text))?.[0] ?? null;
}

function mockAnswer(field: IntakeFieldKey, text: string): IntakeFieldValue {
  if (text.length <= 40 && MOCK_DECLINE.test(text)) return { status: "not_provided", value: null };
  if (field === "niche") {
    const niche = mockNiche(text);
    return niche ? { status: "provided", value: niche } : { status: "not_provided", value: null };
  }
  if (field === "urgency") {
    // Same order as the backend: "not urgent" wins over "urgent"; unclear
    // answers are not guessed.
    const value = /(مش عاجل|غير عاجل|مش مستعجل|غير مستعجل|براحت)/.test(text)
      ? "normal"
      : /(عاجل|مستعجل|أيام|ايام|بكرة|بكره|غدا|غداً|النهارده|حالا|حالاً)/.test(text)
        ? "urgent"
        : /(أسبوع|اسبوع|أسابيع|اسابيع|شهر)/.test(text)
          ? "soon"
          : null;
    return value ? { status: "provided", value } : { status: "not_provided", value: null };
  }
  return { status: "provided", value: text.trim() };
}


/**
 * Practice mode only (SCRUM-348): the demo lawyer answers a request sent from
 * this browser. Returns the updated request, or null if it isn't found or was
 * already answered.
 */
export function mockAnswerSentRequest(
  requestId: string,
  decision: "accepted" | "declined",
  declineReason: string | null,
): SentRequest | null {
  if (API_URL) return null;
  const intakes = readAll();
  for (const intake of intakes) {
    const current = intake.request;
    if (current?.id !== requestId) continue;
    if (current.status !== "sent" && current.status !== "pending") return null;
    const answered: SentRequest = {
      ...current,
      status: decision,
      respondedAt: new Date().toISOString(),
      declineReason: decision === "declined" ? declineReason : null,
    };
    intake.request = answered;
    writeAll(intakes);
    return answered;
  }
  return null;
}

/**
 * Practice mode only (SCRUM-357): every request sent from this browser with
 * the intake it came from, so the demo lawyer's inbox can show them. Empty
 * when a backend is configured.
 */
export function mockSentRequests(): { intake: Intake; request: SentRequest }[] {
  if (API_URL) return [];
  return readAll()
    .map(withIntakeDefaults)
    .flatMap((intake) =>
      [...intake.previousRequests, ...(intake.request ? [intake.request] : [])].map((request) => ({
        intake,
        request,
      })),
    );
}
