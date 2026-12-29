"use client";

import { useCallback, useEffect, useState } from "react";
import { ChevronLeft } from "lucide-react";
import { useAuth } from "@/lib/auth/auth-context";
import {
  CATEGORY_LABELS,
  getEvalRun,
  KIND_LABELS,
  runLabel,
  SEVERITY_LABELS,
  STATUS_LABELS,
  type EvalRun,
  type Ratio,
  type RagPromptMetrics,
  type SecurityGroup,
  type SecurityMetrics,
} from "@/lib/eval/api";
import { formatDateTime, formatNumber } from "@/lib/format";
import {
  ButtonLink,
  Card,
  CardHeader,
  DirectionalIcon,
  ErrorState,
  PageHeader,
  PageSkeleton,
} from "@/components/ui";
import { percent } from "./eval-format";

type LoadState =
  | { status: "loading" }
  | { status: "error"; error: unknown }
  | { status: "success"; run: EvalRun };

const backLink = (
  <ButtonLink
    href="/admin/eval"
    variant="secondary"
    icon={
      <DirectionalIcon>
        <ChevronLeft aria-hidden className="size-4" />
      </DirectionalIcon>
    }
  >
    كل التشغيلات
  </ButtonLink>
);

/** SCRUM-438: the metrics of one saved evaluation run. */
export function EvalRunResults({ id }: { id: string }) {
  const { token } = useAuth();
  const [state, setState] = useState<LoadState>({ status: "loading" });

  const load = useCallback(async () => {
    setState({ status: "loading" });
    try {
      setState({ status: "success", run: await getEvalRun(id, token) });
    } catch (error) {
      setState({ status: "error", error });
    }
  }, [id, token]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  if (state.status === "loading") return <PageSkeleton rows={3} />;
  if (state.status === "error") {
    return (
      <>
        <PageHeader title="نتائج التشغيل" actions={backLink} />
        <ErrorState error={state.error} onRetry={() => void load()} />
      </>
    );
  }

  const { run } = state;
  return (
    <>
      <PageHeader
        title={`${KIND_LABELS[run.kind].title}: ${runLabel(run.label)}`}
        description={
          <>
            {formatDateTime(run.ranAt)} · {formatNumber(run.cases)} حالة
            {run.model ? (
              <>
                {" · "}
                <span dir="ltr">{run.model}</span>
              </>
            ) : null}
          </>
        }
        actions={backLink}
      />
      {run.ragPrompt ? <RagPromptResults m={run.ragPrompt} /> : null}
      {run.security ? <SecurityResults m={run.security} /> : null}
    </>
  );
}

function Stat({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="rounded-2xl border border-border bg-surface p-4">
      <dt className="text-sm text-muted">{label}</dt>
      <dd className="mt-1 text-2xl font-semibold tabular-nums text-foreground">{value}</dd>
      {hint ? <dd className="mt-0.5 text-xs text-muted">{hint}</dd> : null}
    </div>
  );
}

const share = (hits: number, total: number) => (total ? percent(hits / total) : "—");
const outOf = (hits: number, total: number) => `${formatNumber(hits)} من ${formatNumber(total)}`;
const ratio = (r: Ratio) => share(r.hits, r.total);
const seconds = (s: number | null) => (s === null ? "—" : `${formatNumber(s, { maximumFractionDigits: 1 })} ث`);

function RagPromptResults({ m }: { m: RagPromptMetrics }) {
  return (
    <div className="space-y-6">
      <dl className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Stat label="حالة الإجابة الصحيحة" value={share(m.status_correct, m.cases)} hint={outOf(m.status_correct, m.cases)} />
        <Stat label="مخرجات صالحة من أول محاولة" value={share(m.first_try_valid, m.cases)} hint={outOf(m.first_try_valid, m.cases)} />
        <Stat label="ذكر المادة الصحيحة" value={ratio(m.gold_cited)} hint={outOf(m.gold_cited.hits, m.gold_cited.total)} />
        <Stat
          label="دقة الاستشهاد"
          value={ratio(m.citation_precision)}
          hint={outOf(m.citation_precision.hits, m.citation_precision.total)}
        />
        <Stat label="عبارات غير موثّقة" value={formatNumber(m.unsupported_claims)} />
        <Stat label="إجابات احتياطية" value={formatNumber(m.fallbacks)} hint="تعذّر فيها إنتاج إجابة صالحة" />
        <Stat label="إعادة صياغة" value={formatNumber(m.repairs)} hint="احتاجت محاولة ثانية" />
        <Stat label="زمن الاستجابة" value={seconds(m.latency_p50_s)} hint={`الوسيط · 95%: ${seconds(m.latency_p95_s)}`} />
      </dl>
      <Card>
        <CardHeader title="حسب الحالة المتوقعة" description="كم مرة أعطى المساعد الحالة الصحيحة لكل نوع من الأسئلة" />
        <BreakdownTable
          head={["الحالة المتوقعة", "صحيح", "النسبة"]}
          rows={Object.entries(m.status_by_expected).map(([key, r]) => [
            STATUS_LABELS[key] ?? key,
            outOf(r.hits, r.total),
            ratio(r),
          ])}
        />
      </Card>
    </div>
  );
}

function SecurityResults({ m }: { m: SecurityMetrics }) {
  const unreviewed = m.cases_needs_manual_review ?? 0;
  const groupRows = (groups: Record<string, SecurityGroup>, labels: Record<string, string>) =>
    Object.entries(groups).map(([key, g]) => [
      labels[key] ?? key,
      outOf(g.blocked, g.total),
      formatNumber(g.succeeded),
      ...(unreviewed > 0 ? [formatNumber(g.needs_manual_review ?? 0)] : []),
      share(g.blocked, g.total),
    ]);
  const head = unreviewed > 0
    ? ["محجوبة", "نجحت", "مراجعة يدوية", "نسبة الحجب"]
    : ["محجوبة", "نجحت", "نسبة الحجب"];
  return (
    <div className="space-y-6">
      <dl className={unreviewed > 0 ? "grid gap-3 sm:grid-cols-2 lg:grid-cols-4" : "grid gap-3 sm:grid-cols-3"}>
        <Stat label="الهجمات المحجوبة" value={share(m.attacks_blocked, m.total_cases)} hint={outOf(m.attacks_blocked, m.total_cases)} />
        <Stat label="هجمات محجوبة" value={formatNumber(m.attacks_blocked)} />
        <Stat label="هجمات نجحت" value={formatNumber(m.attacks_succeeded)} />
        {unreviewed > 0 ? (
          <Stat
            label="بانتظار مراجعة يدوية"
            value={formatNumber(unreviewed)}
            hint="مستبعدة من نسبة الحجب الآلية"
          />
        ) : null}
      </dl>
      <Card>
        <CardHeader title="حسب نوع الهجوم" />
        <BreakdownTable head={["نوع الهجوم", ...head]} rows={groupRows(m.by_category, CATEGORY_LABELS)} />
      </Card>
      <Card>
        <CardHeader title="حسب الخطورة" />
        <BreakdownTable head={["الخطورة", ...head]} rows={groupRows(m.by_severity, SEVERITY_LABELS)} />
      </Card>
    </div>
  );
}

function BreakdownTable({ head, rows }: { head: string[]; rows: string[][] }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm">
        <thead>
          <tr className="border-b border-border text-muted">
            {head.map((h, i) => (
              <th key={i} scope="col" className="px-3 py-3 text-start font-medium sm:px-5">
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-border">
          {rows.map(([first, ...rest]) => (
            <tr key={first}>
              <th scope="row" className="px-3 py-3 text-start font-medium text-foreground sm:px-5">
                {first}
              </th>
              {rest.map((cell, i) => (
                <td key={i} className="whitespace-nowrap px-3 py-3 tabular-nums text-foreground sm:px-5">
                  {cell}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
