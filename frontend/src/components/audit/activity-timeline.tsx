"use client";

import { useCallback, useEffect, useState } from "react";
import { Briefcase, CalendarCheck, CalendarX, CheckCircle2, Clock, FilePen, Send, Slash, XCircle } from "lucide-react";
import { useAuth } from "@/lib/auth/auth-context";
import { getTimeline, type TimelineEvent, type TimelineTarget } from "@/lib/audit/timeline";
import { Card, CardBody, Skeleton } from "@/components/ui";
import { formatRequestDate } from "@/components/requests/request-status-badge";

const ACTIONS: Record<string, { label: string; icon: React.ReactNode }> = {
  "request.created": { label: "إرسال الطلب", icon: <Send aria-hidden className="size-3.5" /> },
  "request.accepted": { label: "قبول الطلب", icon: <CheckCircle2 aria-hidden className="size-3.5" /> },
  "request.declined": { label: "الاعتذار عن الطلب", icon: <XCircle aria-hidden className="size-3.5" /> },
  "request.cancelled": { label: "إلغاء الطلب", icon: <Slash aria-hidden className="size-3.5" /> },
  "request.expired": { label: "انتهاء مهلة الرد على الطلب", icon: <Clock aria-hidden className="size-3.5" /> },
  "case.created": { label: "فتح ملف القضية", icon: <Briefcase aria-hidden className="size-3.5" /> },
  "case.notes_updated": { label: "تعديل الملاحظات", icon: <FilePen aria-hidden className="size-3.5" /> },
  "meeting.booked": { label: "حجز موعد", icon: <CalendarCheck aria-hidden className="size-3.5" /> },
  "meeting.cancelled": { label: "إلغاء الموعد", icon: <CalendarX aria-hidden className="size-3.5" /> },
  "case.closed": { label: "إغلاق القضية", icon: <Briefcase aria-hidden className="size-3.5" /> },
};

const ROLE_NAMES: Record<string, string> = { client: "العميل", lawyer: "المحامي", admin: "الإدارة" };

/** Who did it, by role only (SCRUM-418): "أنت", "العميل", "المحامي" or "النظام". */
export function actorLabel(actor: TimelineEvent["actor"], viewerId: string | null): string {
  if (!actor) return "النظام";
  if (viewerId && actor.id === viewerId) return "أنت";
  return ROLE_NAMES[actor.role] ?? "مستخدم";
}

/**
 * SCRUM-418: what happened to a request and its case, oldest first.
 * `refreshKey` reloads it (e.g. the request's status after the lawyer answers).
 */
export function ActivityTimeline({ target, refreshKey }: { target: TimelineTarget; refreshKey?: string }) {
  const { token, user } = useAuth();
  const [events, setEvents] = useState<TimelineEvent[] | null>(null);
  const [failed, setFailed] = useState(false);
  const targetKey = "requestId" in target ? `r:${target.requestId}` : `c:${target.caseId}`;

  const load = useCallback(async () => {
    setFailed(false);
    try {
      setEvents(await getTimeline(target, token));
    } catch {
      setFailed(true);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [targetKey, token]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load, refreshKey]);

  return (
    <Card>
      <CardBody className="space-y-3">
        <h2 className="text-sm font-bold text-foreground">سجل الأحداث</h2>
        {failed ? (
          <p className="text-sm text-muted">
            تعذّر تحميل السجل.{" "}
            <button type="button" className="font-semibold text-primary hover:underline" onClick={() => void load()}>
              إعادة المحاولة
            </button>
          </p>
        ) : events === null ? (
          <div className="space-y-2">
            <Skeleton className="h-4 w-2/3" />
            <Skeleton className="h-4 w-1/2" />
          </div>
        ) : events.length === 0 ? (
          <p className="text-sm text-muted">لا توجد أحداث بعد.</p>
        ) : (
          <ol className="relative space-y-3 border-s border-border ps-5" aria-label="سجل الأحداث">
            {events.map((event) => {
              const meta = ACTIONS[event.action] ?? { label: "حدث آخر", icon: <Clock aria-hidden className="size-3.5" /> };
              return (
                <li key={event.id} className="relative">
                  <span className="absolute -start-[1.95rem] top-0.5 flex size-6 items-center justify-center rounded-full border border-border bg-surface text-primary">
                    {meta.icon}
                  </span>
                  <p className="text-sm text-foreground">
                    <span className="font-semibold">{meta.label}</span>
                    {event.count > 1 ? <span className="text-muted"> ({event.count} مرات)</span> : null}
                  </p>
                  <p className="text-xs text-muted">
                    {actorLabel(event.actor, user?.id ?? null)} · {formatRequestDate(event.createdAt)}
                  </p>
                </li>
              );
            })}
          </ol>
        )}
      </CardBody>
    </Card>
  );
}
