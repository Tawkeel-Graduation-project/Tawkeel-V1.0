"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { ChevronLeft, Inbox, RotateCcw } from "lucide-react";
import { useAuth } from "@/lib/auth/auth-context";
import { NICHE_LABELS } from "@/lib/intake/fields";
import {
  LawyerApiError,
  lawyerErrorCopy,
  listLawyerRequests,
  summaryValue,
  type InboxFilter,
  type LawyerRequest,
} from "@/lib/lawyer/api";
import { isMockMode } from "@/lib/intake/api";
import { Alert, Button, Card, CardBody, EmptyState, ErrorState, PageHeader, PageSkeleton } from "@/components/ui";
import { RequestStatusBadge, formatRequestDate } from "@/components/requests/request-status-badge";
import { cn } from "@/lib/cn";
import { LAWYER_STATUS_HINT, UrgentBadge } from "./request-meta";

type LoadState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "success"; requests: LawyerRequest[] };

const FILTERS: { value: InboxFilter; label: string; empty: string }[] = [
  { value: "sent", label: "بانتظار ردك", empty: "لا توجد طلبات تنتظر ردك." },
  { value: null, label: "الكل", empty: "لم يصلك أي طلب بعد." },
  { value: "accepted", label: "مقبولة", empty: "لم تقبل أي طلب بعد." },
  { value: "declined", label: "معتذر عنها", empty: "لم تعتذر عن أي طلب." },
];

/**
 * SCRUM-357: the lawyer's request inbox. Only this lawyer's requests (the
 * backend enforces it, SCRUM-358), newest first, filtered by status on the
 * server. Re-read on open, on tab focus, and on "تحديث".
 */
export function LawyerRequestsInbox() {
  const { token } = useAuth();
  const [filter, setFilter] = useState<InboxFilter>("sent");
  const [state, setState] = useState<LoadState>({ status: "loading" });
  const [refreshing, setRefreshing] = useState(false);

  const load = useCallback(
    async (quiet = false) => {
      if (quiet) setRefreshing(true);
      else setState({ status: "loading" });
      try {
        setState({ status: "success", requests: await listLawyerRequests(token, filter) });
      } catch (err) {
        const code = err instanceof LawyerApiError ? err.code : "unknown";
        // A failed background refresh keeps the list that is already shown.
        if (!quiet) setState({ status: "error", message: lawyerErrorCopy[code] });
      } finally {
        setRefreshing(false);
      }
    },
    [token, filter],
  );

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
    const onFocus = () => void load(true);
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [load]);

  const active = FILTERS.find((f) => f.value === filter) ?? FILTERS[0];

  return (
    <>
      <PageHeader
        title="صندوق الطلبات"
        description="طلبات العملاء الموجهة إليك. يظهر لكل طلب الملخص الذي وافق عليه العميل فقط."
        actions={
          <Button
            variant="secondary"
            size="sm"
            loading={refreshing}
            disabled={state.status === "loading"}
            icon={<RotateCcw aria-hidden className="size-3.5" />}
            onClick={() => void load(true)}
          >
            تحديث
          </Button>
        }
      />

      {isMockMode ? (
        <Alert tone="info" title="وضع التجربة" className="mb-4">
          بدون خادم، يعرض هذا الصندوق كل الطلبات المرسلة من هذا المتصفح، أيّاً كان المحامي الذي اختاره العميل.
        </Alert>
      ) : null}

      <div role="group" aria-label="تصفية حسب الحالة" className="mb-4 flex flex-wrap gap-2">
        {FILTERS.map((f) => (
          <button
            key={f.label}
            type="button"
            aria-pressed={f.value === filter}
            onClick={() => setFilter(f.value)}
            className={cn(
              "rounded-full border px-3.5 py-1.5 text-sm font-medium transition-colors",
              f.value === filter
                ? "border-primary bg-primary text-primary-foreground"
                : "border-border bg-surface text-foreground hover:border-vivid/50",
            )}
          >
            {f.label}
          </button>
        ))}
      </div>

      {state.status === "loading" ? (
        <PageSkeleton rows={3} />
      ) : state.status === "error" ? (
        <ErrorState title="تعذّر تحميل الطلبات" description={state.message} onRetry={() => void load()} />
      ) : state.requests.length === 0 ? (
        <Card>
          <EmptyState
            icon={<Inbox aria-hidden className="size-6" />}
            title={active.empty}
            description="تصلك الطلبات بعد أن يراجع العميل ملخص قضيته ويوافق عليه ويختارك."
          />
        </Card>
      ) : (
        <ul className="space-y-3" aria-label="قائمة الطلبات">
          {state.requests.map((request) => (
            <li key={request.id}>
              <InboxRow request={request} />
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

export function InboxRow({ request, compact = false }: { request: LawyerRequest; compact?: boolean }) {
  const niche = request.niche ? (NICHE_LABELS[request.niche] ?? request.niche) : "طلب استشارة";
  const preview = request.summary?.overview ?? summaryValue(request.summary, "facts");
  const city = summaryValue(request.summary, "city");

  return (
    <Card data-request={request.id} className="transition-colors hover:border-vivid/40">
      <Link href={`/lawyer/requests/${request.id}`} className="block rounded-[inherit] focus-visible:outline-none">
        <CardBody className={cn("space-y-2", compact && "py-3")}>
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="min-w-0 space-y-1">
              <p className="font-semibold text-foreground">{niche}</p>
              <p className="text-xs text-muted">
                {city ? (
                  <>
                    <span dir="auto">{city}</span> ·{" "}
                  </>
                ) : null}
                وصل في {formatRequestDate(request.createdAt)}
              </p>
            </div>
            <div className="flex items-center gap-1.5">
              <UrgentBadge request={request} />
              <RequestStatusBadge status={request.status} />
            </div>
          </div>

          {preview && !compact ? (
            <p className="line-clamp-2 text-sm leading-relaxed text-foreground" dir="auto">
              {preview}
            </p>
          ) : null}

          <div className="flex items-center justify-between gap-2 text-sm">
            <span className="text-muted">{LAWYER_STATUS_HINT[request.status]}</span>
            <span className="inline-flex items-center gap-1 font-semibold text-primary">
              عرض الطلب
              <ChevronLeft aria-hidden className="size-4" />
            </span>
          </div>
        </CardBody>
      </Link>
    </Card>
  );
}
