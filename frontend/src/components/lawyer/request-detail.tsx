"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { ChevronRight, Lock } from "lucide-react";
import { useAuth } from "@/lib/auth/auth-context";
import { NICHE_LABELS } from "@/lib/intake/fields";
import { LawyerApiError, getLawyerRequest, lawyerErrorCopy, type LawyerRequest } from "@/lib/lawyer/api";
import { useOpenedHere } from "@/lib/notifications/opened";
import { Card, CardBody, ErrorState, PageHeader, PageSkeleton } from "@/components/ui";
import { RequestStatusBadge, formatRequestDate } from "@/components/requests/request-status-badge";
import { ApprovedSummaryView } from "./approved-summary";
import { LAWYER_STATUS_HINT, UrgentBadge } from "./request-meta";
import { AcceptedPanel, RequestResponsePanel } from "./request-response";
import { ActivityTimeline } from "@/components/audit/activity-timeline";

type LoadState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "success"; request: LawyerRequest };

/**
 * SCRUM-357: one request sent to this lawyer: its status and the summary the
 * client approved. SCRUM-348: the lawyer accepts or declines it here, after
 * reading the summary (never from the inbox).
 */
export function LawyerRequestDetail({ id }: { id: string }) {
  const { token } = useAuth();
  const [state, setState] = useState<LoadState>({ status: "loading" });

  const load = useCallback(async () => {
    setState({ status: "loading" });
    try {
      setState({ status: "success", request: await getLawyerRequest(id, token) });
    } catch (err) {
      const code = err instanceof LawyerApiError ? err.code : "unknown";
      setState({ status: "error", message: lawyerErrorCopy[code] });
    }
  }, [id, token]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  // Quiet: a failed refresh keeps the page that is already shown.
  const refresh = useCallback(() => {
    getLawyerRequest(id, token).then(
      (request) => setState({ status: "success", request }),
      () => {},
    );
  }, [id, token]);
  useOpenedHere(refresh);

  const back = (
    <Link href="/lawyer/requests" className="inline-flex items-center gap-1 text-sm font-semibold text-primary hover:underline">
      <ChevronRight aria-hidden className="size-4" />
      صندوق الطلبات
    </Link>
  );

  if (state.status === "loading") return <PageSkeleton rows={4} />;
  if (state.status === "error") {
    return (
      <div className="mx-auto w-full max-w-4xl">
        <div className="mb-4">{back}</div>
        <ErrorState title="تعذّر فتح الطلب" description={state.message} onRetry={() => void load()} />
      </div>
    );
  }

  const { request } = state;
  const niche = request.niche ? (NICHE_LABELS[request.niche] ?? request.niche) : "طلب استشارة";

  return (
    <div className="mx-auto w-full max-w-4xl">
      <div className="mb-4">{back}</div>
      <PageHeader
        title={niche}
        description={`وصل في ${formatRequestDate(request.createdAt)}${
          request.respondedAt ? ` · رددت في ${formatRequestDate(request.respondedAt)}` : ""
        }`}
        actions={
          <div className="flex items-center gap-1.5">
            <UrgentBadge request={request} />
            <RequestStatusBadge status={request.status} />
          </div>
        }
      />

      <AcceptedPanel request={request} />

      <Card className="mb-4">
        <CardBody className="space-y-2">
          <p className="text-sm text-foreground">{LAWYER_STATUS_HINT[request.status]}</p>
          {request.status === "declined" && request.declineReason ? (
            <p className="rounded-lg bg-surface-muted px-3 py-2 text-sm">
              <span className="font-semibold">سبب الاعتذار الذي أرسلته: </span>
              <span dir="auto">{request.declineReason}</span>
            </p>
          ) : null}
          <p className="flex items-start gap-1.5 text-xs text-muted">
            <Lock aria-hidden className="mt-0.5 size-3 shrink-0" />
            تعرض هذه الصفحة الملخص الذي وافق العميل على مشاركته فقط، دون محادثته مع المساعد.
          </p>
        </CardBody>
      </Card>

      <ApprovedSummaryView summary={request.summary} />

      {/* The answer comes after the summary, so it is read first (SCRUM-348). */}
      <div className="mt-4">
        <RequestResponsePanel
          request={request}
          onAnswered={(updated) => setState({ status: "success", request: updated })}
          onStale={() => void load()}
        />
      </div>

      <div className="mt-4">
        <ActivityTimeline target={{ requestId: request.id }} refreshKey={request.status} />
      </div>
    </div>
  );
}
