"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { ChevronLeft } from "lucide-react";
import { useAuth } from "@/lib/auth/auth-context";
import { listClientRequests, type ClientRequest } from "@/lib/intake/api";
import { intakeErrorMessage } from "@/lib/intake/copy";
import { NICHE_LABELS } from "@/lib/intake/fields";
import { requestStatusLabel } from "@/lib/requests/status";
import { ButtonLink, Card, CardBody, CardHeader, EmptyState, ErrorState, Skeleton } from "@/components/ui";
import { RequestStatusBadge, formatRequestDate } from "./request-status-badge";

/** How many requests the home card shows; the rest are on «طلباتي». */
export const RECENT_REQUESTS_LIMIT = 3;

type LoadState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "success"; requests: ClientRequest[] };

/**
 * SCRUM-606: the «طلباتك الأخيرة» card on the client home page. Shows the
 * newest requests the client sent, with their status, and links to each
 * request page. The list comes from the same endpoint as «طلباتي»
 * (GET /client/requests, already newest first), and like that page it is
 * re-read when the tab regains focus, so the two show the same statuses.
 */
export function RecentRequestsCard() {
  const { token } = useAuth();
  const [state, setState] = useState<LoadState>({ status: "loading" });

  const load = useCallback(
    async (quiet = false) => {
      if (!quiet) setState({ status: "loading" });
      try {
        setState({ status: "success", requests: await listClientRequests(token) });
      } catch (err) {
        // A failed background refresh keeps what is already shown.
        if (!quiet) setState({ status: "error", message: intakeErrorMessage(err) });
      }
    },
    [token],
  );

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
    const onFocus = () => void load(true);
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [load]);

  const hasMore = state.status === "success" && state.requests.length > RECENT_REQUESTS_LIMIT;

  return (
    <Card className="mt-6">
      <CardHeader
        title="طلباتك الأخيرة"
        description="حالة الطلبات التي أرسلتها إلى المحامين"
        action={
          state.status === "success" && state.requests.length > 0 ? (
            <Link href="/client/requests" className="text-sm font-semibold text-primary hover:underline">
              {hasMore ? "عرض كل الطلبات" : "طلباتي"}
            </Link>
          ) : undefined
        }
      />
      <CardBody className="p-0">
        {state.status === "loading" ? (
          <div role="status" aria-label="جارٍ تحميل طلباتك…" className="space-y-3 p-5">
            {Array.from({ length: 2 }, (_, i) => (
              <div key={i} className="space-y-2">
                <Skeleton className="h-4 w-1/3" />
                <Skeleton className="h-3 w-1/2" />
              </div>
            ))}
          </div>
        ) : state.status === "error" ? (
          <ErrorState title="تعذّر تحميل طلباتك" description={state.message} onRetry={() => void load()} />
        ) : state.requests.length === 0 ? (
          <EmptyState
            title="لا توجد طلبات بعد"
            description="عندما ترسل طلبًا إلى محامٍ سيظهر هنا مع حالته."
            action={<ButtonLink href="/client/requests">اطلب محاميًا</ButtonLink>}
          />
        ) : (
          <ul aria-label="طلباتك الأخيرة" className="divide-y divide-border">
            {state.requests.slice(0, RECENT_REQUESTS_LIMIT).map((request) => (
              <li key={request.id} data-request={request.id}>
                <RecentRequestRow request={request} />
              </li>
            ))}
          </ul>
        )}
      </CardBody>
    </Card>
  );
}

function RecentRequestRow({ request }: { request: ClientRequest }) {
  const niche = request.niche ? (NICHE_LABELS[request.niche] ?? request.niche) : null;
  const content = (
    <>
      <div className="min-w-0 flex-1 space-y-1">
        <p className="font-semibold text-foreground">
          {request.lawyerName ? (
            <>
              إلى <span dir="auto">{request.lawyerName}</span>
            </>
          ) : (
            "طلب إلى محامٍ"
          )}
        </p>
        <p className="text-xs text-muted">
          {niche ? <>{niche} · </> : null}
          أُرسل في {formatRequestDate(request.createdAt)}
        </p>
      </div>
      <RequestStatusBadge status={request.status} label={requestStatusLabel(request)} />
    </>
  );

  // Requests made before intakes existed have no request page to open.
  if (!request.intakeId) {
    return <div className="flex items-center gap-3 px-5 py-4">{content}</div>;
  }
  return (
    <Link
      href={`/client/requests/${request.intakeId}`}
      className="group flex items-center gap-3 px-5 py-4 transition-colors hover:bg-surface-muted"
    >
      {content}
      <ChevronLeft aria-hidden className="size-4 shrink-0 text-muted group-hover:text-primary" />
    </Link>
  );
}
