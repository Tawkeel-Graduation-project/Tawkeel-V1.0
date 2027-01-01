/**
 * In-app notifications for the bell (SCRUM-572; backend SCRUM-570, PRD S3).
 * Contract: docs/notifications.md.
 *
 * With NEXT_PUBLIC_API_URL set:
 *
 *   GET  {API}/notifications/unread-count  -> { unread }        20 calls a minute
 *   GET  {API}/notifications?before=<id>   -> { items, next_before }, newest first
 *   POST {API}/notifications/{id}/read     -> the notification
 *   POST {API}/notifications/read-all      -> { updated }
 *   429 + Retry-After over the limit; 403 consent_required
 *
 * `message` is Arabic text written by the server and `link` is the page for the
 * signed-in user's role. Users only ever get their own notifications (enforced
 * by the backend).
 *
 * Without a backend (practice mode) a few samples live in memory. `role` picks
 * the samples there, and the fallback page for a link we refuse.
 */
import { roleHome, type Role } from "@/lib/auth/types";
import {
  AppError,
  CONSENT_REQUIRED_TITLE_AR,
  RATE_LIMITED_TITLE_AR,
  RATE_LIMIT_MESSAGE_AR,
  errorCopy,
  getErrorKind,
  type AppErrorKind,
} from "@/lib/errors";
import { errorCode, noticeConsentRequired } from "@/lib/legal/api";

export interface AppNotification {
  id: string;
  message: string;
  link: string;
  isRead: boolean;
  createdAt: string;
}

export interface NotificationPage {
  items: AppNotification[];
  /** Pass as `before` for the next page; null when there are no more. */
  nextBefore: string | null;
}

/** An AppError that also keeps what the bell needs: the wait and the consent case. */
export class NotificationsError extends AppError {
  constructor(
    kind: AppErrorKind,
    status?: number,
    /** Seconds to wait, for a 429. */
    public retryAfter: number | null = null,
    public consentRequired = false,
  ) {
    super(kind, undefined, status);
  }
}

export function notificationsErrorCopy(err: unknown): { title: string; description: string } {
  if (err instanceof NotificationsError) {
    if (err.status === 429) return { title: RATE_LIMITED_TITLE_AR, description: RATE_LIMIT_MESSAGE_AR };
    if (err.consentRequired) {
      return {
        title: CONSENT_REQUIRED_TITLE_AR,
        description: "وافق على شروط الاستخدام وإشعار الخصوصية أولاً، ثم افتح الإشعارات.",
      };
    }
  }
  return errorCopy[getErrorKind(err)];
}

/** An unread count that fits the badge. */
export function badgeText(unread: number): string {
  return unread > 99 ? "99+" : String(unread);
}

/** Only pages inside the app: anything that could leave it goes to the role's home. */
export function safeLink(link: string, role: Role): string {
  return /^\/(?![/\\])[^\s\\]*$/.test(link) ? link : roleHome[role];
}

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");
/** A call that hangs must not stop the polling. */
const TIMEOUT_MS = 10_000;

interface NotificationResponse {
  id: string;
  message: string;
  link: string;
  is_read: boolean;
  created_at: string;
}

async function call<T>(
  token: string | null,
  method: "GET" | "POST",
  path: string,
  /** False for background calls: they must not bring up the consent screen. */
  askConsent = true,
): Promise<T> {
  let res: Response;
  try {
    res = await fetch(API_URL + path, {
      method,
      cache: "no-store",
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  } catch {
    throw new NotificationsError("network");
  }
  if (res.ok) return (await res.json()) as T;

  const consent = askConsent
    ? await noticeConsentRequired(res)
    : res.status === 403 && (await errorCode(res)) === "consent_required";
  const seconds = Number(res.headers.get("Retry-After"));
  throw new NotificationsError(
    AppError.fromStatus(res.status).kind,
    res.status,
    res.status === 429 && seconds > 0 ? seconds : null,
    consent,
  );
}

// --- practice mode -------------------------------------------------------------

const practice: Record<Role, AppNotification[]> = {
  client: [
    {
      id: "practice-c2",
      message: "تم قبول طلبك من أ. سارة عبد الرحمن.",
      link: "/client/requests",
      isRead: false,
      createdAt: "2026-12-20T10:30:00Z",
    },
    {
      id: "practice-c1",
      message: "انتهت مهلة الرد على طلبك. يمكنك اختيار محامٍ آخر.",
      link: "/client/requests",
      isRead: true,
      createdAt: "2026-12-18T08:00:00Z",
    },
  ],
  lawyer: [
    {
      id: "practice-l2",
      message: "وصلك طلب استشارة جديد. راجع ملخص القضية ورُدّ عليه.",
      link: "/lawyer/requests",
      isRead: false,
      createdAt: "2026-12-20T10:30:00Z",
    },
    {
      id: "practice-l1",
      message: "تم التحقق من حسابك، وأصبح ملفك ظاهراً للعملاء.",
      link: "/lawyer/profile",
      isRead: true,
      createdAt: "2026-12-15T12:00:00Z",
    },
  ],
  admin: [],
};

// --- public API ----------------------------------------------------------------

/** What the bell polls. Never brings up the consent screen by itself. */
export async function getUnreadCount(token: string | null, role: Role): Promise<number> {
  if (!API_URL) return practice[role].filter((n) => !n.isRead).length;
  return (await call<{ unread: number }>(token, "GET", "/notifications/unread-count", false)).unread;
}

export async function listNotifications(
  token: string | null,
  role: Role,
  before?: string,
): Promise<NotificationPage> {
  if (!API_URL) return { items: practice[role].map((n) => ({ ...n })), nextBefore: null };
  const query = before ? `?before=${encodeURIComponent(before)}` : "";
  const page = await call<{ items: NotificationResponse[]; next_before: string | null }>(
    token,
    "GET",
    `/notifications${query}`,
  );
  return {
    items: page.items.map((n) => ({
      id: n.id,
      message: n.message,
      link: safeLink(n.link, role),
      isRead: n.is_read,
      createdAt: n.created_at,
    })),
    nextBefore: page.next_before,
  };
}

export async function markNotificationRead(token: string | null, role: Role, id: string): Promise<void> {
  if (!API_URL) {
    practice[role] = practice[role].map((n) => (n.id === id ? { ...n, isRead: true } : n));
    return;
  }
  await call<unknown>(token, "POST", `/notifications/${encodeURIComponent(id)}/read`);
}

export async function markAllNotificationsRead(token: string | null, role: Role): Promise<void> {
  if (!API_URL) {
    practice[role] = practice[role].map((n) => ({ ...n, isRead: true }));
    return;
  }
  await call<unknown>(token, "POST", "/notifications/read-all");
}
