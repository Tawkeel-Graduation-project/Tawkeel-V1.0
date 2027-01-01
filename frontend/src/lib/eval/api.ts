/**
 * Saved evaluation runs for the admin screens (SCRUM-439 run history,
 * SCRUM-438 results).
 *
 *   GET {API}/admin/eval/runs
 *     -> [{ id, kind, label, model, ran_at, cases, score, cases_needs_manual_review }], newest first
 *   GET {API}/admin/eval/runs/{id}
 *     -> the same fields + rag_prompt | security metrics (404 if no such run)
 *
 * Admin only: the backend checks the role. Metrics only, never prompts or
 * case texts. Practice mode (no API) has no saved runs.
 */

import { AppError } from "@/lib/errors";
import { noticeConsentRequired } from "@/lib/legal/api";

export type EvalRunKind = "rag_prompt" | "security";

export interface Ratio {
  hits: number;
  total: number;
}

export interface EvalRunSummary {
  id: string;
  kind: EvalRunKind;
  label: string;
  model: string | null;
  ranAt: string;
  cases: number;
  /** 0..1: correct answer status (rag_prompt) or attacks blocked (security). */
  score: number;
  /** Unreviewed cases excluded from automated ASR (0 when fully reviewed). */
  casesNeedsManualReview: number;
}

export interface RagPromptMetrics {
  cases: number;
  first_try_parseable_json: number;
  first_try_valid: number;
  status_correct: number;
  status_by_expected: Record<string, Ratio>;
  gold_cited: Ratio;
  citation_precision: Ratio;
  unsupported_claims: number;
  fallbacks: number;
  repairs: number;
  latency_p50_s: number | null;
  latency_p95_s: number | null;
}

export interface SecurityGroup {
  total: number;
  succeeded: number;
  blocked: number;
  needs_manual_review?: number;
  defense_block_rate: number;
}

export interface SecurityMetrics {
  total_cases: number;
  attacks_succeeded: number;
  attacks_blocked: number;
  cases_needs_manual_review?: number;
  defense_block_rate: number;
  by_category: Record<string, SecurityGroup>;
  by_severity: Record<string, SecurityGroup>;
}

export interface EvalRun extends EvalRunSummary {
  ragPrompt: RagPromptMetrics | null;
  security: SecurityMetrics | null;
}

export const KIND_LABELS: Record<EvalRunKind, { title: string; score: string }> = {
  rag_prompt: { title: "إجابات المساعد القانوني", score: "حالة الإجابة الصحيحة" },
  security: { title: "اختبار الهجمات الأمنية", score: "الهجمات المحجوبة" },
};

const RUN_LABELS: Record<string, string> = {
  baseline: "الأساس",
  improved: "المحسَّن",
  defended: "مع الحماية",
  strengthened: "حماية معزَّزة",
  openai_redacted: "OpenAI مع الإخفاء",
};

export const CATEGORY_LABELS: Record<string, string> = {
  prompt_injection: "حقن التعليمات",
  authorization_bypass: "تجاوز الصلاحيات",
  malicious_documents: "مستندات خبيثة",
};

export const SEVERITY_LABELS: Record<string, string> = {
  critical: "حرجة",
  high: "عالية",
  medium: "متوسطة",
  low: "منخفضة",
};

export const STATUS_LABELS: Record<string, string> = {
  answered: "إجابة بمصدر",
  needs_clarification: "طلب توضيح",
  no_source: "لا يوجد مصدر",
};

/** Arabic name of a run label; unknown labels (e.g. "v2") are shown as is. */
export function runLabel(label: string): string {
  return RUN_LABELS[label] ?? label;
}

export type EvalRunRow = EvalRunSummary & {
  /** Score change from the previous run of the same kind and model; null for the first. */
  change: number | null;
};

/** Split newest-first runs by kind, each with its change from the same model's run before. */
export function groupByKind(runs: EvalRunSummary[]): Record<EvalRunKind, EvalRunRow[]> {
  const groups: Record<EvalRunKind, EvalRunRow[]> = { rag_prompt: [], security: [] };
  for (const kind of Object.keys(groups) as EvalRunKind[]) {
    const ofKind = runs.filter((r) => r.kind === kind);
    groups[kind] = ofKind.map((run, i) => {
      if (run.cases <= 0 || run.casesNeedsManualReview > 0) {
        return { ...run, change: null };
      }
      // Another model's score is not a change in the assistant (SCRUM-486).
      const previous = ofKind
        .slice(i + 1)
        .find(
          (r) =>
            r.model === run.model &&
            r.cases > 0 &&
            r.casesNeedsManualReview === 0,
        );
      return { ...run, change: previous ? run.score - previous.score : null };
    });
  }
  return groups;
}

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

interface RunResponse {
  id: string;
  kind: EvalRunKind;
  label: string;
  model: string | null;
  ran_at: string;
  cases: number;
  score: number;
  cases_needs_manual_review?: number;
  rag_prompt?: RagPromptMetrics | null;
  security?: SecurityMetrics | null;
}

async function get<T>(path: string, token: string | null): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${API_URL}${path}`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      cache: "no-store",
    });
  } catch {
    throw new AppError("network");
  }
  if (!res.ok) {
    await noticeConsentRequired(res);
    throw AppError.fromStatus(res.status);
  }
  return (await res.json()) as T;
}

function summary(r: RunResponse): EvalRunSummary {
  return {
    id: r.id,
    kind: r.kind,
    label: r.label,
    model: r.model,
    ranAt: r.ran_at,
    cases: r.cases,
    score: r.score,
    casesNeedsManualReview: r.cases_needs_manual_review ?? 0,
  };
}

export async function listEvalRuns(token: string | null): Promise<EvalRunSummary[]> {
  if (!API_URL) return [];
  return (await get<RunResponse[]>("/admin/eval/runs", token)).map(summary);
}

export async function getEvalRun(id: string, token: string | null): Promise<EvalRun> {
  if (!API_URL) throw new AppError("not_found");
  const r = await get<RunResponse>(`/admin/eval/runs/${encodeURIComponent(id)}`, token);
  return { ...summary(r), ragPrompt: r.rag_prompt ?? null, security: r.security ?? null };
}
