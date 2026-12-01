"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { Briefcase, CalendarDays, ChevronLeft, Inbox } from "lucide-react";
import { useAuth } from "@/lib/auth/auth-context";
import { LawyerApiError, lawyerErrorCopy, listLawyerRequests, type LawyerRequest } from "@/lib/lawyer/api";
import { Card, CardBody, CardHeader, EmptyState, Skeleton } from "@/components/ui";
import { cn } from "@/lib/cn";
import { InboxRow } from "./requests-inbox";

const LATEST = 3;

type LoadState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "success"; waiting: LawyerRequest[] };

/**
 * SCRUM-357: the dashboard's "new requests" count and latest requests, from
 * the inbox (requests still waiting for this lawyer). Cases and appointments
 * stay placeholders until their stories.
 */
export function LawyerDashboardOverview() {
  const { token } = useAuth();
  const [state, setState] = useState<LoadState>({ status: "loading" });

  useEffect(() => {
    let cancelled = false;
    listLawyerRequests(token, "sent")
      .then((waiting) => {
        if (!cancelled) setState({ status: "success", waiting });
      })
      .catch((err) => {
        const code = err instanceof LawyerApiError ? err.code : "unknown";
        if (!cancelled) setState({ status: "error", message: lawyerErrorCopy[code] });
      });
    return () => {
      cancelled = true;
    };
  }, [token]);

  const newCount = state.status === "success" ? String(state.waiting.length) : null;
  const stats = [
    {
      label: "طلبات جديدة",
      icon: Inbox,
      tile: "bg-linear-to-br from-vivid-2 to-vivid text-white",
      bar: "bg-vivid",
      value: newCount,
    },
    // Real counts come from their stories (cases: SCRUM-360, schedule later).
    { label: "قضايا نشطة", icon: Briefcase, tile: "bg-secondary text-white", bar: "bg-secondary", value: undefined },
    {
      label: "مواعيد هذا الأسبوع",
      icon: CalendarDays,
      tile: "bg-primary-soft text-primary",
      bar: "bg-vivid-2",
      value: undefined,
    },
  ];

  return (
    <>
      <div className="grid gap-4 sm:grid-cols-3">
        {stats.map(({ label, icon: Icon, tile, bar, value }) => (
          <Card key={label} className="relative overflow-hidden p-5">
            <span aria-hidden className={cn("absolute inset-x-0 top-0 h-1", bar)} />
            <div className="flex items-center gap-4">
              <span className={cn("flex size-11 items-center justify-center rounded-xl shadow-sm", tile)}>
                <Icon aria-hidden className="size-5" />
              </span>
              <div>
                <p className="text-sm text-muted">{label}</p>
                {value === undefined ? (
                  <p className="text-2xl font-bold" aria-label="غير متاح بعد">
                    —
                  </p>
                ) : value === null ? (
                  state.status === "error" ? (
                    <p className="text-2xl font-bold" aria-label="تعذّر التحميل">
                      —
                    </p>
                  ) : (
                    <Skeleton className="mt-1 h-7 w-10" />
                  )
                ) : (
                  <p className="text-2xl font-bold" data-stat="new-requests">
                    {value}
                  </p>
                )}
              </div>
            </div>
          </Card>
        ))}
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
