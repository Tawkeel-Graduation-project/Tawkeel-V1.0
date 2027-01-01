"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { BarChart3, ChevronRight } from "lucide-react";
import { useAuth } from "@/lib/auth/auth-context";
import {
  groupByKind,
  KIND_LABELS,
  listEvalRuns,
  runLabel,
  type EvalRunKind,
  type EvalRunRow,
  type EvalRunSummary,
} from "@/lib/eval/api";
import { formatDateTime, formatNumber } from "@/lib/format";
import {
  Badge,
  Card,
  CardHeader,
  DirectionalIcon,
  EmptyState,
  ErrorState,
  PageHeader,
  PageSkeleton,
} from "@/components/ui";
import { percent, ScoreChange } from "./eval-format";

type LoadState =
  | { status: "loading" }
  | { status: "error"; error: unknown }
  | { status: "success"; runs: EvalRunSummary[] };

const KINDS: EvalRunKind[] = ["rag_prompt", "security"];

/** SCRUM-439: every saved evaluation run, newest first, one list per kind. */
export function EvalRunHistory() {
  const { token } = useAuth();
  const [state, setState] = useState<LoadState>({ status: "loading" });

  const load = useCallback(async () => {
    setState({ status: "loading" });
    try {
      setState({ status: "success", runs: await listEvalRuns(token) });
    } catch (error) {
      setState({ status: "error", error });
    }
  }, [token]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  return (
    <>
      <PageHeader
        title="التقييم"
        description="تشغيلات التقييم المحفوظة ونتيجة كل تشغيل، مع التغيّر عن التشغيل السابق من النوع نفسه وبالنموذج نفسه."
      />
      {state.status === "loading" ? (
        <PageSkeleton rows={4} />
      ) : state.status === "error" ? (
        <ErrorState error={state.error} onRetry={() => void load()} />
      ) : state.runs.length === 0 ? (
        <Card>
          <EmptyState
            icon={<BarChart3 aria-hidden className="size-6" />}
            title="لا توجد تشغيلات تقييم محفوظة"
            description="تظهر هنا نتائج سكربتات التقييم بعد حفظها في مجلد النتائج."
          />
        </Card>
      ) : (
        <div className="space-y-6">
          {KINDS.map((kind) => {
            const rows = groupByKind(state.runs)[kind];
            return rows.length ? <KindSection key={kind} kind={kind} rows={rows} /> : null;
          })}
        </div>
      )}
    </>
  );
}

function KindSection({ kind, rows }: { kind: EvalRunKind; rows: EvalRunRow[] }) {
  const labels = KIND_LABELS[kind];
  return (
    <Card>
      <CardHeader
        title={labels.title}
        description={`${formatNumber(rows.length)} تشغيلات · النتيجة: ${labels.score}`}
      />
      <ul className="divide-y divide-border" aria-label={labels.title}>
        {rows.map((run) => (
          <li key={run.id}>
            <RunRow run={run} />
          </li>
        ))}
      </ul>
    </Card>
  );
}

function RunRow({ run }: { run: EvalRunRow }) {
  const unreviewed = run.casesNeedsManualReview;
  return (
    <Link
      href={`/admin/eval/${encodeURIComponent(run.id)}`}
      className="flex items-center gap-4 px-5 py-4 transition-colors hover:bg-surface-muted focus-visible:bg-surface-muted focus-visible:outline-none"
    >
      <div className="min-w-0 flex-1 space-y-1">
        <p className="font-semibold text-foreground">
          <bdi>{runLabel(run.label)}</bdi>
        </p>
        <p className="text-xs text-muted">
          {formatDateTime(run.ranAt)} · {formatNumber(run.cases)} حالة
          {unreviewed > 0 ? (
            <>
              {" · "}
              <span className="font-medium text-warning">
                {formatNumber(unreviewed)} بانتظار المراجعة
              </span>
            </>
          ) : null}
          {run.model ? (
            <>
              {" · "}
              <span dir="ltr">{run.model}</span>
            </>
          ) : null}
        </p>
      </div>
      <div className="flex shrink-0 flex-col items-end gap-1">
        <span className="text-lg font-semibold tabular-nums text-foreground">
          {run.cases ? percent(run.score) : "—"}
        </span>
        {unreviewed > 0 ? (
          <Badge tone="warning">نتيجة مؤقتة</Badge>
        ) : (
          <ScoreChange change={run.change} />
        )}
      </div>
      <DirectionalIcon className="text-muted">
        <ChevronRight aria-hidden className="size-4" />
      </DirectionalIcon>
    </Link>
  );
}
