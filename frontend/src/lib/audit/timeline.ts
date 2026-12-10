/**
 * Activity log of one request and its case (SCRUM-418, backend SCRUM-419).
 *
 *   GET {API}/audit/timeline?request_id=… | ?case_id=…
 *     -> [{ id, action, actor: { id, role, name } | null, created_at }], oldest first
 *
 * Who did what and when, never the content. The backend hides the lawyer's
 * note edits from the client, and the client's name from the lawyer until
 * the request is accepted; the screen shows roles only anyway.
 *
 * Practice mode: built from the request sent in this browser.
 */

import { isMockMode, mockSentRequests } from "@/lib/intake/api";
import { noticeConsentRequired } from "@/lib/legal/api";

export interface TimelineEvent {
  id: string;
  action: string;
  actor: { id: string; role: string } | null;
  createdAt: string;
  /** Consecutive identical events (e.g. note saves) shown as one line. */
  count: number;
}

export type TimelineTarget = { requestId: string } | { caseId: string };

export class TimelineError extends Error {}

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

export async function getTimeline(target: TimelineTarget, token: string | null): Promise<TimelineEvent[]> {
  const raw = API_URL ? await real(target, token) : mock(target);
  return groupRepeats(inLogicalOrder(raw));
}

// Events written in one transaction share a timestamp (accepting a request
// also opens its case), and the server breaks such ties randomly. Within the
// same time, show them in the order they logically happen.
const ACTION_ORDER = [
  "request.created",
  "request.accepted",
  "request.declined",
  "request.cancelled",
  "request.expired",
  "case.created",
  "case.notes_updated",
  "case.closed",
];

export function inLogicalOrder<T extends { action: string; createdAt: string }>(events: T[]): T[] {
  const rank = (a: string) => {
    const i = ACTION_ORDER.indexOf(a);
    return i < 0 ? ACTION_ORDER.length : i;
  };
  return events
    .map((e, i) => ({ e, i }))
    .sort(
      (x, y) =>
        new Date(x.e.createdAt).getTime() - new Date(y.e.createdAt).getTime() ||
        rank(x.e.action) - rank(y.e.action) ||
        x.i - y.i,
    )
    .map(({ e }) => e);
}

/** Merge runs of the same action by the same actor into one line (latest time). */
export function groupRepeats(events: Omit<TimelineEvent, "count">[]): TimelineEvent[] {
  const out: TimelineEvent[] = [];
  for (const event of events) {
    const last = out[out.length - 1];
    if (last && last.action === event.action && last.actor?.id === event.actor?.id) {
      last.count += 1;
      last.createdAt = event.createdAt;
    } else {
      out.push({ ...event, count: 1 });
    }
  }
  return out;
}

interface TimelineResponse {
  id: string;
  action: string;
  actor: { id: string; role: string; name: string | null } | null;
  created_at: string;
}

async function real(target: TimelineTarget, token: string | null) {
  const query = "requestId" in target ? `request_id=${target.requestId}` : `case_id=${target.caseId}`;
  let res: Response;
  try {
    res = await fetch(`${API_URL}/audit/timeline?${encodeURI(query)}&limit=500`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
  } catch {
    throw new TimelineError("network");
  }
  if (!res.ok) {
    await noticeConsentRequired(res);
    throw new TimelineError(String(res.status));
  }
  const data = (await res.json()) as TimelineResponse[];
  return data.map((e) => ({
    id: e.id,
    action: e.action,
    actor: e.actor ? { id: e.actor.id, role: e.actor.role } : null,
    createdAt: e.created_at,
  }));
}

function mock(target: TimelineTarget): Omit<TimelineEvent, "count">[] {
  if (!isMockMode) return [];
  const requestId = "requestId" in target ? target.requestId : target.caseId.replace(/^practice-/, "");
  const found = mockSentRequests().find(({ request }) => request.id === requestId);
  if (!found) return [];
  const { request } = found;
  const client = { id: "practice-client", role: "client" };
  const lawyer = { id: "practice-lawyer", role: "lawyer" };
  const events: Omit<TimelineEvent, "count">[] = [
    { id: `${request.id}-created`, action: "request.created", actor: client, createdAt: request.createdAt },
  ];
  if (request.respondedAt && (request.status === "accepted" || request.status === "declined")) {
    events.push({
      id: `${request.id}-${request.status}`,
      action: `request.${request.status}`,
      actor: lawyer,
      createdAt: request.respondedAt,
    });
    if (request.status === "accepted") {
      events.push({ id: `${request.id}-case`, action: "case.created", actor: lawyer, createdAt: request.respondedAt });
    }
  }
  return events;
}
