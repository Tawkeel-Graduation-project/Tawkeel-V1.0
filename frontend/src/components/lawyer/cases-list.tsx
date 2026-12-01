"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { Briefcase, ChevronLeft } from "lucide-react";
import { useAuth } from "@/lib/auth/auth-context";
import { NICHE_LABELS } from "@/lib/intake/fields";
import {
  LawyerApiError,
  lawyerErrorCopy,
  summaryValue,
} from "@/lib/lawyer/api";
import {
  CASE_STATUS_LABELS,
  listLawyerCases,
  type LawyerCase,
} from "@/lib/lawyer/cases";
import {
  Badge,
  Card,
  CardBody,
  EmptyState,
  ErrorState,
  PageHeader,
  PageSkeleton,
} from "@/components/ui";
import { formatRequestDate } from "@/components/requests/request-status-badge";

type LoadState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "success"; cases: LawyerCase[] };

/** SCRUM-360: the lawyer's cases (one per accepted request), newest first. */
export function LawyerCasesList() {
  const { token } = useAuth();
  const [state, setState] = useState<LoadState>({ status: "loading" });

  const load = useCallback(async () => {
    setState({ status: "loading" });
    try {
      setState({ status: "success", cases: await listLawyerCases(token) });
    } catch (err) {
      const code = err instanceof LawyerApiError ? err.code : "unknown";
      setState({ status: "error", message: lawyerErrorCopy[code] });
    }
  }, [token]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  return (
    <>
      <PageHeader
        title="القضايا"
        description="القضايا التي قبلتها. يُفتح ملف قضية تلقائياً عند قبول طلب عميل."
      />
      {state.status === "loading" ? (
        <PageSkeleton rows={3} />
      ) : state.status === "error" ? (
        <ErrorState
          title="تعذّر تحميل القضايا"
          description={state.message}
          onRetry={() => void load()}
        />
      ) : state.cases.length === 0 ? (
        <Card>
          <EmptyState
            icon={<Briefcase aria-hidden className="size-6" />}
            title="لا توجد قضايا بعد"
            description="عندما تقبل طلباً من صندوق الطلبات، تظهر قضيته هنا."
          />
        </Card>
      ) : (
        <ul className="space-y-3" aria-label="قائمة القضايا">
          {state.cases.map((c) => (
            <li key={c.id}>
              <CaseRow item={c} />
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

function CaseRow({ item }: { item: LawyerCase }) {
  const niche = item.niche ? (NICHE_LABELS[item.niche] ?? item.niche) : "قضية";
  const preview = item.summary?.overview ?? summaryValue(item.summary, "facts");
  return (
    <Card className="transition-colors hover:border-vivid/40">
      <Link
        href={`/lawyer/cases/${encodeURIComponent(item.id)}`}
        className="block rounded-[inherit] focus-visible:outline-none"
      >
        <CardBody className="space-y-2">
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="min-w-0 space-y-1">
              <p className="font-semibold text-foreground">{niche}</p>
              <p className="text-xs text-muted">
                {item.clientName ? (
                  <>
                    <span dir="auto">{item.clientName}</span> ·{" "}
                  </>
                ) : null}
                فُتحت في {formatRequestDate(item.createdAt)}
              </p>
            </div>
            <Badge tone={item.status === "open" ? "success" : "neutral"}>
              {CASE_STATUS_LABELS[item.status]}
            </Badge>
          </div>
          {preview ? (
            <p
              className="line-clamp-2 text-sm leading-relaxed text-foreground"
              dir="auto"
            >
              {preview}
            </p>
          ) : null}
          <div className="flex justify-end text-sm">
            <span className="inline-flex items-center gap-1 font-semibold text-primary">
              فتح القضية
              <ChevronLeft aria-hidden className="size-4" />
            </span>
          </div>
        </CardBody>
      </Link>
    </Card>
  );
}
