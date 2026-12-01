"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { Briefcase, CalendarDays, ChevronLeft, Inbox } from "lucide-react";
import { useAuth } from "@/lib/auth/auth-context";
import { LawyerApiError, lawyerErrorCopy, listLawyerRequests, type LawyerRequest } from "@/lib/lawyer/api";
import { listLawyerCases } from "@/lib/lawyer/cases";
import { Card, CardBody, CardHeader, EmptyState, Skeleton } from "@/components/ui";
import { cn } from "@/lib/cn";
import { InboxRow } from "./requests-inbox";

const LATEST = 3;

type LoadState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "success"; waiting: LawyerRequest[]; openCases: number };

/**
 * SCRUM-357: the dashboard's "new requests" count and latest requests, from
 * the inbox (requests still waiting for this lawyer), plus the number of open
 * cases (SCRUM-360). Appointments are marked "coming soon" until the schedule
 * story lands.
 */
export function LawyerDashboardOverview() {
  const { token } = useAuth();
  const [state, setState] = useState<LoadState>({ status: "loading" });

  useEffect(() => {
    let cancelled = false;
    Promise.all([listLawyerRequests(token, "sent"), listLawyerCases(token)])
      .then(([waiting, cases]) => {
        const openCases = cases.filter((c) => c.status === "open").length;
        if (!cancelled) setState({ status: "success", waiting, openCases });
      })
      .catch((err) => {
        const code = err instanceof LawyerApiError ? err.code : "unknown";
        if (!cancelled) setState({ status: "error", message: lawyerErrorCopy[code] });
      });
    return () => {
      cancelled = true;
    };
  }, [token]);

  const loaded = state.status === "success";
  const stats: { label: string; icon: typeof Inbox; value: string | null; id?: string }[] = [
    { label: "طلبات جديدة", icon: Inbox, value: loaded ? String(state.waiting.length) : null, id: "new-requests" },
    { label: "قضايا مفتوحة", icon: Briefcase, value: loaded ? String(state.openCases) : null, id: "open-cases" },
  ];

  return (
    <>
      <div className="grid grid-cols-2 gap-4 sm:grid-cols-3">
        {stats.map(({ label, icon: Icon, value, id }) => (
          <Card key={label} className="p-5">
            <p className="flex items-center gap-2 text-sm text-muted">
              <Icon aria-hidden className="size-4 shrink-0" />
              {label}
            </p>
            {value !== null ? (
              <p className="mt-2 text-3xl font-bold tabular-nums" data-stat={id}>
                {value}
              </p>
            ) : state.status === "error" ? (
              <p className="mt-2 text-3xl font-bold" aria-label="تعذّر التحميل">
                —
              </p>
            ) : (
              <Skeleton className="mt-3 h-8 w-12" />
            )}
          </Card>
        ))}
        {/* Appointments arrive with the schedule story; say so instead of showing a blank number. */}
        <Card className="col-span-2 p-5 sm:col-span-1">
          <p className="flex items-center gap-2 text-sm text-muted">
            <CalendarDays aria-hidden className="size-4 shrink-0" />
            مواعيد هذا الأسبوع
          </p>
          <p className="mt-3 text-sm text-muted">قريبًا</p>
        </Card>
      </div>

      <Card className="mt-6">
        <CardHeader
          title="أحدث الطلبات"
          description="طلبات العملاء التي تنتظر ردّك"
          action={
            <Link
              href="/lawyer/requests"
              className="inline-flex items-center gap-1 text-sm font-semibold text-primary hover:underline"
            >
              كل الطلبات
              <ChevronLeft aria-hidden className="size-4" />
            </Link>
          }
        />
        <CardBody className={cn(state.status === "success" && state.waiting.length > 0 ? "space-y-3" : "p-0")}>
          {state.status === "loading" ? (
            <div className="space-y-3 p-5">
              <Skeleton className="h-20 w-full" />
              <Skeleton className="h-20 w-full" />
            </div>
          ) : state.status === "error" ? (
            <EmptyState title="تعذّر تحميل الطلبات" description={state.message} />
          ) : state.waiting.length === 0 ? (
            <EmptyState
              title="لا توجد طلبات جديدة"
              description="ستظهر هنا طلبات العملاء بعد موافقتهم على ملخص القضية."
            />
          ) : (
            state.waiting.slice(0, LATEST).map((r) => <InboxRow key={r.id} request={r} compact />)
          )}
        </CardBody>
      </Card>
    </>
  );
}
