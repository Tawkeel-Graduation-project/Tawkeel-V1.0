"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { ChevronRight, Lock, Mail, User } from "lucide-react";
import { useAuth } from "@/lib/auth/auth-context";
import { NICHE_LABELS } from "@/lib/intake/fields";
import { LawyerApiError, lawyerErrorCopy } from "@/lib/lawyer/api";
import {
  CASE_NOTES_MAX_LENGTH,
  CASE_STATUS_LABELS,
  getLawyerCase,
  saveCaseNotes,
  type LawyerCase,
} from "@/lib/lawyer/cases";
import {
  Badge,
  Button,
  Card,
  CardBody,
  ErrorState,
  PageHeader,
  PageSkeleton,
} from "@/components/ui";
import { formatRequestDate } from "@/components/requests/request-status-badge";
import { ApprovedSummaryView } from "./approved-summary";
import { ActivityTimeline } from "@/components/audit/activity-timeline";

/**
 * Notes are saved after this long without typing (SCRUM-360). Each save is
 * one event in the audit timeline, so it should not fire on every keystroke.
 */
export const NOTES_AUTOSAVE_MS = 15_000;

type LoadState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "gone" }
  | { status: "success"; item: LawyerCase };

/** SCRUM-360: one case: the client's contact, the approved summary, private notes. */
export function LawyerCaseDetail({ id }: { id: string }) {
  const { token } = useAuth();
  const [state, setState] = useState<LoadState>({ status: "loading" });

  const load = useCallback(async () => {
    setState({ status: "loading" });
    try {
      setState({ status: "success", item: await getLawyerCase(id, token) });
    } catch (err) {
      const code = err instanceof LawyerApiError ? err.code : "unknown";
      setState({ status: "error", message: lawyerErrorCopy[code] });
    }
  }, [id, token]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  const back = (
    <Link
      href="/lawyer/cases"
      className="inline-flex items-center gap-1 text-sm font-semibold text-primary hover:underline"
    >
      <ChevronRight aria-hidden className="size-4" />
      القضايا
    </Link>
  );

  if (state.status === "loading") return <PageSkeleton rows={4} />;
  if (state.status === "error") {
    return (
      <div className="mx-auto w-full max-w-4xl">
        <div className="mb-4">{back}</div>
        <ErrorState
          title="تعذّر فتح القضية"
          description={state.message}
          onRetry={() => void load()}
        />
      </div>
    );
  }

  if (state.status === "gone") {
    return (
      <div className="mx-auto w-full max-w-4xl">
        <div className="mb-4">{back}</div>
        <ErrorState
          title="لم تعد هذه القضية متاحة"
          description="ربما حذف العميل بياناته، فحُذفت القضية معها. لم تُحفظ ملاحظاتك الأخيرة."
        />
      </div>
    );
  }

  const { item } = state;
  const niche = item.niche ? (NICHE_LABELS[item.niche] ?? item.niche) : "قضية";

  return (
    <div className="mx-auto w-full max-w-4xl">
      <div className="mb-4">{back}</div>
      <PageHeader
        title={niche}
        description={`فُتحت في ${formatRequestDate(item.createdAt)}`}
        actions={
          <Badge tone={item.status === "open" ? "success" : "neutral"}>
            {CASE_STATUS_LABELS[item.status]}
          </Badge>
        }
      />

      <Card className="mb-4">
        <CardBody className="space-y-2">
          <h2 className="text-sm font-bold text-foreground">العميل</h2>
          <p className="flex items-center gap-2 text-sm text-foreground">
            <User aria-hidden className="size-4 shrink-0 text-muted" />
            <span dir="auto">{item.clientName ?? "غير متوفر"}</span>
          </p>
          {item.clientEmail ? (
            <p className="flex items-center gap-2 text-sm">
              <Mail aria-hidden className="size-4 shrink-0 text-muted" />
              <a
                href={`mailto:${item.clientEmail}`}
                className="text-primary hover:underline"
                dir="ltr"
              >
                {item.clientEmail}
              </a>
            </p>
          ) : null}
          <p className="text-xs text-muted">
            تظهر بيانات العميل بعد قبولك للطلب فقط، ليتواصل معك بشأن القضية.
          </p>
        </CardBody>
      </Card>

      <ApprovedSummaryView summary={item.summary} />

      <div className="mt-4">
        <CaseNotes
          item={item}
          onSaved={(saved) => setState({ status: "success", item: saved })}
          onGone={() => setState({ status: "gone" })}
        />
      </div>

      <div className="mt-4">
        <ActivityTimeline target={{ caseId: item.id }} refreshKey={item.updatedAt} />
      </div>
    </div>
  );
}

type SaveState = "saved" | "dirty" | "saving" | "error";

const SAVE_LABELS: Record<SaveState, string> = {
  saved: "محفوظة",
  dirty: "تغييرات غير محفوظة، ستُحفظ تلقائياً بعد توقفك عن الكتابة",
  saving: "جارٍ الحفظ…",
  error: "تعذّر الحفظ",
};

/**
 * The lawyer's private notes. Saved automatically 15 s after the last
 * keystroke, with "حفظ الآن" for an immediate save, when leaving the page, and
 * a browser warning on closing the tab with unsaved changes.
 */
function CaseNotes({
  item,
  onSaved,
  onGone,
}: {
  item: LawyerCase;
  onSaved: (item: LawyerCase) => void;
  /** The case was deleted with its client's data (SCRUM-560). */
  onGone: () => void;
}) {
  const { token } = useAuth();
  const [notes, setNotes] = useState(item.notes);
  const [saveState, setSaveState] = useState<SaveState>("saved");
  const savedRef = useRef(item.notes);
  const latestRef = useRef(item.notes);

  const save = useCallback(async () => {
    const text = latestRef.current;
    if (text === savedRef.current) return;
    setSaveState("saving");
    try {
      const saved = await saveCaseNotes(item.id, text, token);
      savedRef.current = text;
      setSaveState(latestRef.current === text ? "saved" : "dirty");
      onSaved({ ...saved, notes: latestRef.current });
    } catch (err) {
      if (err instanceof LawyerApiError && err.code === "not_found") {
        savedRef.current = latestRef.current; // nothing left to save on leaving
        onGone();
        return;
      }
      setSaveState("error");
    }
  }, [item.id, token, onSaved, onGone]);

  // Autosave after a pause in typing.
  useEffect(() => {
    if (notes === savedRef.current) return;
    const timer = window.setTimeout(() => void save(), NOTES_AUTOSAVE_MS);
    return () => window.clearTimeout(timer);
  }, [notes, save]);

  // Leaving the page (another route): save what is left. Closing the tab: warn.
  useEffect(() => {
    const onBeforeUnload = (e: BeforeUnloadEvent) => {
      if (latestRef.current !== savedRef.current) e.preventDefault();
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => {
      window.removeEventListener("beforeunload", onBeforeUnload);
      if (latestRef.current !== savedRef.current) {
        void saveCaseNotes(item.id, latestRef.current, token).catch(
          () => undefined,
        );
      }
    };
  }, [item.id, token]);

  return (
    <Card>
      <CardBody className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-bold text-foreground">
            ملاحظاتك على القضية
          </h2>
          <span
            role="status"
            className={
              saveState === "error"
                ? "text-xs text-danger"
                : "text-xs text-muted"
            }
          >
            {SAVE_LABELS[saveState]}
          </span>
        </div>
        <p className="flex items-start gap-1.5 text-xs text-muted">
          <Lock aria-hidden className="mt-0.5 size-3 shrink-0" />
          ملاحظات خاصة بك، لا يراها العميل.
        </p>
        <textarea
          value={notes}
          onChange={(e) => {
            latestRef.current = e.target.value;
            setNotes(e.target.value);
            setSaveState(
              e.target.value === savedRef.current ? "saved" : "dirty",
            );
          }}
          maxLength={CASE_NOTES_MAX_LENGTH}
          rows={8}
          dir="auto"
          aria-label="ملاحظاتك على القضية"
          placeholder="مثلاً: الأوراق المطلوبة من العميل، المواعيد، خطة العمل…"
          className="w-full resize-y rounded-xl border border-border bg-surface px-3 py-2 text-sm leading-relaxed text-foreground placeholder:text-muted/70 focus:border-primary/50 focus:outline-none focus:ring-2 focus:ring-primary/20"
        />
        <div className="flex items-center justify-between gap-2">
          <span className="text-[11px] text-muted">
            {notes.length} / {CASE_NOTES_MAX_LENGTH}
          </span>
          <Button
            size="sm"
            variant="secondary"
            loading={saveState === "saving"}
            disabled={saveState === "saved"}
            onClick={() => void save()}
          >
            {saveState === "error" ? "إعادة المحاولة" : "حفظ الآن"}
          </Button>
        </div>
      </CardBody>
    </Card>
  );
}
