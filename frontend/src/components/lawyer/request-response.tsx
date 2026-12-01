"use client";

import { useEffect, useId, useState } from "react";
import { AlertCircle, Briefcase, CheckCircle2, X, XCircle } from "lucide-react";
import { useAuth } from "@/lib/auth/auth-context";
import {
  DECLINE_REASON_MAX_LENGTH,
  LawyerApiError,
  acceptLawyerRequest,
  declineLawyerRequest,
  lawyerErrorCopy,
  type LawyerRequest,
} from "@/lib/lawyer/api";
import { Button, ButtonLink, Card, CardBody } from "@/components/ui";
import { cn } from "@/lib/cn";

/**
 * Ready-made decline reasons (SCRUM-348). The chosen one, plus any note, is
 * sent as the reason and shown to the client, so they can pick a better
 * matching lawyer.
 */
export const DECLINE_REASONS = [
  "القضية خارج نطاق تخصصي.",
  "لا أستطيع متابعة قضايا جديدة حالياً.",
  "مكان القضية خارج نطاق عملي.",
  "الميزانية لا تتناسب مع أتعاب هذه القضية.",
] as const;

/** The reason sent to the backend: the chosen reason, then the note. */
export function composeDeclineReason(choice: string | null, note: string): string | null {
  const parts = [choice, note.trim()].filter((p): p is string => Boolean(p));
  const text = parts.join(" ");
  return text ? text.slice(0, DECLINE_REASON_MAX_LENGTH) : null;
}

function errorMessage(err: unknown): string {
  const code = err instanceof LawyerApiError ? err.code : "unknown";
  return lawyerErrorCopy[code];
}

interface DialogProps {
  open: boolean;
  title: string;
  description: string;
  icon: React.ReactNode;
  loading: boolean;
  error: string | null;
  confirmLabel: string;
  confirmVariant?: "primary" | "danger";
  onConfirm: () => void;
  onCancel: () => void;
  children?: React.ReactNode;
}

function ResponseDialog({
  open,
  title,
  description,
  icon,
  loading,
  error,
  confirmLabel,
  confirmVariant = "primary",
  onConfirm,
  onCancel,
  children,
}: DialogProps) {
  const titleId = useId();
  const descId = useId();

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !loading) onCancel();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open, loading, onCancel]);

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div
        aria-hidden
        className="absolute inset-0 bg-foreground/40 backdrop-blur-[2px]"
        onClick={loading ? undefined : onCancel}
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={descId}
        className="relative w-full max-w-md rounded-2xl border border-border bg-surface p-5 text-start shadow-xl"
      >
        <button
          type="button"
          onClick={onCancel}
          disabled={loading}
          aria-label="إغلاق"
          className="absolute end-3 top-3 rounded-md p-1 text-muted transition hover:bg-surface-muted hover:text-foreground disabled:opacity-50"
        >
          <X aria-hidden className="size-4" />
        </button>

        <div className="flex items-start gap-3">
          {icon}
          <div className="min-w-0 space-y-1">
            <h2 id={titleId} className="text-base font-bold text-foreground">
              {title}
            </h2>
            <p id={descId} className="text-sm leading-relaxed text-muted">
              {description}
            </p>
          </div>
        </div>

        {children}

        {error ? (
          <div role="alert" className="mt-4 flex items-start gap-2 rounded-xl border border-danger/30 bg-danger-soft p-3 text-xs text-danger">
            <AlertCircle aria-hidden className="mt-0.5 size-4 shrink-0" />
            <span>{error}</span>
          </div>
        ) : null}

        <div className="mt-5 flex flex-wrap items-center justify-end gap-2">
          <Button variant="secondary" onClick={onCancel} disabled={loading}>
            إلغاء
          </Button>
          <Button variant={confirmVariant} onClick={onConfirm} loading={loading}>
            {confirmLabel}
          </Button>
        </div>
      </div>
    </div>
  );
}

/**
 * SCRUM-348: accept or decline a request that is waiting for this lawyer.
 * Both answers are final, so each one is confirmed first. Calls
 * `onAnswered` with the updated request.
 */
export function RequestResponsePanel({
  request,
  onAnswered,
  onStale,
}: {
  request: LawyerRequest;
  onAnswered: (request: LawyerRequest) => void;
  /** The request was answered elsewhere (409): reload it when the dialog closes. */
  onStale?: () => void;
}) {
  const { token } = useAuth();
  const [dialog, setDialog] = useState<"accept" | "decline" | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [choice, setChoice] = useState<string | null>(null);
  const [note, setNote] = useState("");
  const [stale, setStale] = useState(false);

  if (request.status !== "sent" && request.status !== "pending") return null;

  function close() {
    if (loading) return;
    setDialog(null);
    setError(null);
    if (stale) onStale?.();
  }

  async function answer(action: "accept" | "decline") {
    setLoading(true);
    setError(null);
    try {
      const updated =
        action === "accept"
          ? await acceptLawyerRequest(request.id, token)
          : await declineLawyerRequest(request.id, composeDeclineReason(choice, note), token);
      setDialog(null);
      onAnswered(updated);
    } catch (err) {
      if (err instanceof LawyerApiError && err.code === "already_answered") setStale(true);
      setError(errorMessage(err));
    } finally {
      setLoading(false);
    }
  }

  const remaining = DECLINE_REASON_MAX_LENGTH - (composeDeclineReason(choice, note)?.length ?? 0);

  return (
    <>
      <Card className="mb-4">
        <CardBody className="space-y-3">
          <div>
            <h2 className="text-sm font-bold text-foreground">ردك على الطلب</h2>
            <p className="mt-1 text-sm text-muted">
              بعد قراءة الملخص أعلاه، اختر ردك. سيصل ردك إلى العميل، ولا يمكن تغييره بعد الإرسال.
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button icon={<CheckCircle2 aria-hidden className="size-4" />} onClick={() => setDialog("accept")}>
              قبول الطلب
            </Button>
            <Button
              variant="secondary"
              icon={<XCircle aria-hidden className="size-4" />}
              onClick={() => setDialog("decline")}
            >
              الاعتذار عن الطلب
            </Button>
          </div>
        </CardBody>
      </Card>

      <ResponseDialog
        open={dialog === "accept"}
        title="قبول هذا الطلب؟"
        description="سيُفتح ملف قضية لهذا العميل، وسيُبلَّغ بأنك قبلت طلبه. لا يمكن التراجع عن القبول بعد ذلك."
        icon={
          <span className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-success-soft text-success">
            <Briefcase aria-hidden className="size-5" />
          </span>
        }
        loading={loading}
        error={error}
        confirmLabel="نعم، أقبل الطلب"
        onConfirm={() => void answer("accept")}
        onCancel={close}
      />

      <ResponseDialog
        open={dialog === "decline"}
        title="الاعتذار عن هذا الطلب"
        description="سيظهر السبب للعميل ليختار محامياً أنسب. لا يمكن التراجع عن الاعتذار بعد إرساله."
        icon={
          <span className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-danger-soft text-danger">
            <XCircle aria-hidden className="size-5" />
          </span>
        }
        loading={loading}
        error={error}
        confirmLabel="إرسال الاعتذار"
        confirmVariant="danger"
        onConfirm={() => void answer("decline")}
        onCancel={close}
      >
        <fieldset className="mt-4 space-y-2" disabled={loading}>
          <legend className="mb-2 text-sm font-semibold text-foreground">السبب (اختياري)</legend>
          <div className="flex flex-wrap gap-2">
            {DECLINE_REASONS.map((reason) => (
              <button
                key={reason}
                type="button"
                aria-pressed={choice === reason}
                onClick={() => setChoice(choice === reason ? null : reason)}
                className={cn(
                  "rounded-full border px-3 py-1.5 text-xs transition focus:outline-none focus-visible:ring-2 focus-visible:ring-ring/40",
                  choice === reason
                    ? "border-primary bg-primary-soft font-semibold text-primary"
                    : "border-border bg-surface text-foreground hover:bg-surface-muted",
                )}
              >
                {reason}
              </button>
            ))}
          </div>
          <label className="block pt-2 text-xs font-medium text-muted" htmlFor="decline-note">
            سبب آخر أو توضيح للعميل
          </label>
          <textarea
            id="decline-note"
            value={note}
            onChange={(e) => setNote(e.target.value)}
            rows={3}
            maxLength={DECLINE_REASON_MAX_LENGTH}
            dir="auto"
            className="w-full resize-none rounded-xl border border-border bg-surface px-3 py-2 text-sm text-foreground placeholder:text-muted/70 focus:border-primary/50 focus:outline-none focus:ring-2 focus:ring-primary/20"
            placeholder="مثلاً: أنصحك بمحامٍ متخصص في قضايا الإيجار."
          />
          {remaining < 50 ? (
            <p className={cn("text-[11px]", remaining < 0 ? "text-danger" : "text-muted")}>
              متبقٍ {Math.max(remaining, 0)} حرفاً.
            </p>
          ) : null}
        </fieldset>
      </ResponseDialog>
    </>
  );
}

/** After accepting: what happened, and the way to the case (SCRUM-359/360). */
export function AcceptedPanel({ request }: { request: LawyerRequest }) {
  if (request.status !== "accepted") return null;
  return (
    <Card className="mb-4 border-success/30 bg-success-soft/40">
      <CardBody className="flex flex-wrap items-center justify-between gap-3">
        <p className="flex items-start gap-2 text-sm text-foreground">
          <CheckCircle2 aria-hidden className="mt-0.5 size-4 shrink-0 text-success" />
          قبلت هذا الطلب، وفُتح ملف قضية لهذا العميل.
        </p>
        {request.caseId ? (
          // The case page comes with SCRUM-360; until then this opens the case list.
          <ButtonLink href="/lawyer/cases" size="sm" icon={<Briefcase aria-hidden className="size-4" />}>
            فتح القضية
          </ButtonLink>
        ) : null}
      </CardBody>
    </Card>
  );
}
