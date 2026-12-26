"use client";

import { useCallback, useEffect, useId, useRef, useState } from "react";
import { Check, FileText, Eye, RotateCcw, ShieldCheck, X } from "lucide-react";
import { useAuth } from "@/lib/auth/auth-context";
import { NICHE_LABELS } from "@/lib/intake/fields";
import { formatDateTime, formatNumber } from "@/lib/format";
import {
  approveVerification,
  DOC_KINDS,
  DOC_LABELS,
  listVerificationQueue,
  loadVerificationDocument,
  REJECTION_LABELS,
  REJECTION_NOTE_MAX,
  REJECTION_REASONS,
  rejectionProblem,
  rejectVerification,
  ReviewApiError,
  reviewErrorCopy,
  type DocKind,
  type QueueItem,
  type RejectionReason,
} from "@/lib/verification/api";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  ErrorState,
  PageHeader,
  PageSkeleton,
  Spinner,
  TextArea,
} from "@/components/ui";

type LoadState =
  | { status: "loading" }
  | { status: "error"; error: unknown }
  | { status: "success"; items: QueueItem[] };

function errorText(error: unknown): string {
  return error instanceof ReviewApiError ? reviewErrorCopy[error.code] : reviewErrorCopy.unknown;
}

function displayName(item: QueueItem): string {
  return item.fullName ?? "محامٍ بدون اسم";
}

/**
 * SCRUM-549 (story SCRUM-494, PRD A1): lawyers waiting for verification,
 * oldest first. The admin opens each document, then approves, or rejects with
 * a reason the lawyer sees. The backend checks the admin role, logs every
 * document view and every decision, and deletes the images after a decision.
 */
export function VerificationQueue() {
  const { token } = useAuth();
  const [state, setState] = useState<LoadState>({ status: "loading" });
  const [done, setDone] = useState<string | null>(null);

  const load = useCallback(async () => {
    setState({ status: "loading" });
    try {
      setState({ status: "success", items: await listVerificationQueue(token) });
    } catch (error) {
      setState({ status: "error", error });
    }
  }, [token]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  const onDecided = useCallback((item: QueueItem, message: string) => {
    setDone(message);
    setState((s) =>
      s.status === "success" ? { ...s, items: s.items.filter((i) => i.profileId !== item.profileId) } : s,
    );
  }, []);

  return (
    <>
      <PageHeader
        title="مراجعة التحقق"
        description="طلبات المحامين المنتظرة للتحقق، الأقدم أولاً. افتح المستندات ثم اعتمد الطلب أو ارفضه مع ذكر السبب."
        actions={
          state.status === "success" ? (
            <Button variant="secondary" icon={<RotateCcw aria-hidden className="size-4" />} onClick={() => void load()}>
              تحديث
            </Button>
          ) : null
        }
      />
      {done ? (
        <Alert tone="success" className="mb-4">
          {done}
        </Alert>
      ) : null}
      {state.status === "loading" ? (
        <PageSkeleton rows={3} />
      ) : state.status === "error" ? (
        <ErrorState
          error={state.error}
          description={state.error instanceof ReviewApiError ? errorText(state.error) : undefined}
          onRetry={() => void load()}
        />
      ) : state.items.length === 0 ? (
        <Card>
          <EmptyState
            icon={<ShieldCheck aria-hidden className="size-6" />}
            title="لا توجد طلبات تحقق منتظرة"
            description="تظهر هنا طلبات المحامين بعد رفع مستندات التحقق."
          />
        </Card>
      ) : (
        <div className="space-y-6">
          <p className="text-sm text-muted">{formatNumber(state.items.length)} طلبات منتظرة</p>
          {state.items.map((item) => (
            <ReviewCard key={item.profileId} item={item} token={token} onDecided={onDecided} onReload={load} />
          ))}
        </div>
      )}
    </>
  );
}

function ReviewCard({
  item,
  token,
  onDecided,
  onReload,
}: {
  item: QueueItem;
  token: string | null;
  onDecided: (item: QueueItem, message: string) => void;
  onReload: () => void;
}) {
  const name = displayName(item);
  const [mode, setMode] = useState<"idle" | "confirm-approve" | "reject">("idle");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ReviewApiError | null>(null);

  async function run(action: () => Promise<void>, message: string) {
    setBusy(true);
    setError(null);
    try {
      await action();
      onDecided(item, message);
    } catch (e) {
      setError(e instanceof ReviewApiError ? e : new ReviewApiError("unknown"));
      setBusy(false);
    }
  }

  return (
    <Card>
      <CardHeader
        title={<bdi>{name}</bdi>}
        description={item.submittedAt ? `أُرسل في ${formatDateTime(item.submittedAt)}` : undefined}
      />
      <CardBody className="space-y-5">
        <dl className="grid gap-x-6 gap-y-3 text-sm sm:grid-cols-2">
          <Detail label="البريد الإلكتروني">
            <span dir="ltr">{item.email}</span>
          </Detail>
          <Detail label="رقم القيد بالنقابة">
            {item.barCardNumber ? <span dir="ltr">{item.barCardNumber}</span> : <Missing />}
          </Detail>
          <Detail label="المدينة">{item.city ?? <Missing />}</Detail>
          <Detail label="التخصصات">
            {item.niches.length ? (
              <span className="flex flex-wrap gap-1.5">
                {item.niches.map((n) => (
                  <Badge key={n}>{NICHE_LABELS[n] ?? n}</Badge>
                ))}
              </span>
            ) : (
              <Missing />
            )}
          </Detail>
        </dl>

        <section aria-label="مستندات التحقق" className="space-y-2">
          <h3 className="text-sm font-semibold">مستندات التحقق</h3>
          <p className="text-xs text-muted">يُسجَّل كل فتح لمستند في سجل التدقيق.</p>
          <ul className="grid gap-3 sm:grid-cols-2">
            {DOC_KINDS.map((kind) => (
              <li key={kind}>
                <DocumentTile profileId={item.profileId} kind={kind} onFile={item.documents[kind]} token={token} />
              </li>
            ))}
          </ul>
        </section>

        {error ? (
          <Alert tone="danger" title="لم يتم الإجراء">
            <p>{reviewErrorCopy[error.code]}</p>
            {error.code === "not_pending" ? (
              <Button size="sm" variant="secondary" className="mt-2" onClick={onReload}>
                تحديث القائمة
              </Button>
            ) : null}
          </Alert>
        ) : null}

        {mode === "reject" ? (
          <RejectForm
            busy={busy}
            onCancel={() => {
              setMode("idle");
              setError(null);
            }}
            onSubmit={(reason, note) =>
              void run(
                () => rejectVerification(item.profileId, reason, note, token),
                `تم رفض طلب ${name}، وسيرى المحامي سبب الرفض.`,
              )
            }
          />
        ) : mode === "confirm-approve" ? (
          <div className="space-y-3 rounded-lg border border-border bg-surface-muted p-4">
            <p className="text-sm">
              بعد الاعتماد يظهر <bdi>{name}</bdi> للعملاء كمحامٍ موثَّق، وتُحذف صور المستندات.
            </p>
            <div className="flex flex-wrap gap-2">
              <Button
                loading={busy}
                icon={<Check aria-hidden className="size-4" />}
                onClick={() =>
                  void run(() => approveVerification(item.profileId, token), `تم اعتماد ${name} كمحامٍ موثَّق.`)
                }
              >
                تأكيد الاعتماد
              </Button>
              <Button variant="ghost" disabled={busy} onClick={() => setMode("idle")}>
                إلغاء
              </Button>
            </div>
          </div>
        ) : (
          <div className="flex flex-wrap gap-2">
            <Button icon={<Check aria-hidden className="size-4" />} onClick={() => setMode("confirm-approve")}>
              اعتماد
            </Button>
            <Button
              variant="secondary"
              icon={<X aria-hidden className="size-4" />}
              onClick={() => {
                setMode("reject");
                setError(null);
              }}
            >
              رفض مع ذكر السبب
            </Button>
          </div>
        )}
      </CardBody>
    </Card>
  );
}

function Detail({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="space-y-0.5">
      <dt className="text-xs text-muted">{label}</dt>
      <dd className="text-foreground">{children}</dd>
    </div>
  );
}

function Missing() {
  return <span className="text-muted">غير مذكور</span>;
}

type DocState =
  | { status: "closed" }
  | { status: "loading" }
  | { status: "error"; code: ReviewApiError["code"] }
  | { status: "open"; url: string; isImage: boolean };

/**
 * One document. It is fetched only when the admin asks (each view is audited),
 * kept as an object URL in memory, and the URL is revoked on close/unmount.
 */
function DocumentTile({
  profileId,
  kind,
  onFile,
  token,
}: {
  profileId: string;
  kind: DocKind;
  onFile: boolean;
  token: string | null;
}) {
  const [doc, setDoc] = useState<DocState>({ status: "closed" });
  const urlRef = useRef<string | null>(null);
  // Bumped on close and unmount, so a document that arrives later is dropped
  // instead of leaving a decrypted image in memory.
  const requestRef = useRef(0);

  const release = useCallback(() => {
    if (urlRef.current) URL.revokeObjectURL(urlRef.current);
    urlRef.current = null;
  }, []);

  useEffect(
    () => () => {
      requestRef.current += 1;
      release();
    },
    [release],
  );

  async function open() {
    const request = ++requestRef.current;
    setDoc({ status: "loading" });
    try {
      const blob = await loadVerificationDocument(profileId, kind, token);
      if (request !== requestRef.current) return;
      release();
      const url = URL.createObjectURL(blob);
      urlRef.current = url;
      setDoc({ status: "open", url, isImage: blob.type.startsWith("image/") });
    } catch (e) {
      if (request !== requestRef.current) return;
      setDoc({ status: "error", code: e instanceof ReviewApiError ? e.code : "unknown" });
    }
  }

  function close() {
    requestRef.current += 1;
    release();
    setDoc({ status: "closed" });
  }

  const label = DOC_LABELS[kind];

  return (
    <div className="flex h-full flex-col gap-2 rounded-lg border border-border p-3">
      <div className="flex items-center justify-between gap-2">
        <span className="text-sm font-medium">{label}</span>
        {!onFile ? (
          <Badge tone="warning">لم يُرفع</Badge>
        ) : doc.status === "open" ? (
          <Button size="sm" variant="ghost" onClick={close}>
            إخفاء
          </Button>
        ) : (
          <Button
            size="sm"
            variant="secondary"
            loading={doc.status === "loading"}
            icon={<Eye aria-hidden className="size-4" />}
            onClick={() => void open()}
            aria-label={`عرض ${label}`}
          >
            عرض
          </Button>
        )}
      </div>
      {doc.status === "loading" ? (
        <div className="flex aspect-[4/3] items-center justify-center rounded-md bg-surface-muted">
          <Spinner label="جارٍ تحميل المستند" />
        </div>
      ) : doc.status === "error" ? (
        <p role="alert" className="text-xs text-danger">
          {reviewErrorCopy[doc.code]}
        </p>
      ) : doc.status === "open" ? (
        doc.isImage ? (
          // A decrypted blob: next/image cannot optimise an object URL.
          // eslint-disable-next-line @next/next/no-img-element
          <img
            src={doc.url}
            alt={label}
            className="aspect-[4/3] w-full rounded-md bg-surface-muted object-contain"
          />
        ) : (
          <a
            href={doc.url}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-2 text-sm font-medium text-primary underline-offset-4 hover:underline"
          >
            <FileText aria-hidden className="size-4" />
            فتح الملف في نافذة جديدة
          </a>
        )
      ) : null}
    </div>
  );
}

function RejectForm({
  busy,
  onCancel,
  onSubmit,
}: {
  busy: boolean;
  onCancel: () => void;
  onSubmit: (reason: RejectionReason, note: string) => void;
}) {
  const selectId = useId();
  const [reason, setReason] = useState<RejectionReason | "">("");
  const [note, setNote] = useState("");
  const [tried, setTried] = useState(false);

  const problem = rejectionProblem(reason, note);
  const reasonError = tried && !reason ? problem ?? undefined : undefined;
  const noteError = tried && reason && problem ? problem : undefined;
  const length = note.trim().length;

  return (
    <form
      className="space-y-4 rounded-lg border border-border bg-surface-muted p-4"
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        setTried(true);
        if (!problem && reason) onSubmit(reason, note);
      }}
    >
      <div className="space-y-1.5">
        <label htmlFor={selectId} className="block text-sm font-medium">
          سبب الرفض
          <span className="ms-1 text-danger" aria-hidden>
            *
          </span>
        </label>
        <select
          id={selectId}
          value={reason}
          required
          disabled={busy}
          aria-invalid={reasonError ? true : undefined}
          aria-describedby={reasonError ? `${selectId}-error` : undefined}
          onChange={(e) => setReason(e.target.value as RejectionReason | "")}
          className={`h-10 w-full rounded-lg border bg-surface px-3 text-sm text-foreground transition-colors focus:outline-none focus:ring-2 focus:ring-ring/40 disabled:opacity-60 ${reasonError ? "border-danger" : "border-border"}`}
        >
          <option value="">اختر السبب</option>
          {REJECTION_REASONS.map((r) => (
            <option key={r} value={r}>
              {REJECTION_LABELS[r]}
            </option>
          ))}
        </select>
        {reasonError ? (
          <p id={`${selectId}-error`} className="text-xs text-danger">
            {reasonError}
          </p>
        ) : null}
      </div>
      <TextArea
        label={reason === "other" ? "ملاحظة للمحامي" : "ملاحظة للمحامي (اختياري)"}
        required={reason === "other"}
        value={note}
        disabled={busy}
        maxLength={REJECTION_NOTE_MAX + 50}
        onChange={(e) => setNote(e.target.value)}
        error={noteError}
        hint={`يرى المحامي السبب والملاحظة، ويمكنه رفع المستندات من جديد. ${formatNumber(length)} / ${formatNumber(REJECTION_NOTE_MAX)}`}
      />
      <div className="flex flex-wrap gap-2">
        <Button type="submit" variant="danger" loading={busy} icon={<X aria-hidden className="size-4" />}>
          تأكيد الرفض
        </Button>
        <Button variant="ghost" disabled={busy} onClick={onCancel}>
          إلغاء
        </Button>
      </div>
    </form>
  );
}
