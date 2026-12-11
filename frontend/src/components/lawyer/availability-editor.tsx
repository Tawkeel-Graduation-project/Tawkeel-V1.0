"use client";

/**
 * The lawyer's availability (SCRUM-379, PRD L3): weekly hours and time off.
 *
 * Weekly hours are edited day by day and saved together (the API replaces the
 * whole week in one call). Time off is added and removed one item at a time.
 * All times are Cairo time, whatever the browser's time zone. Matching
 * (SCRUM-352) uses both to rank lawyers by their next free time.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { CalendarOff, Trash2 } from "lucide-react";
import { useAuth } from "@/lib/auth/auth-context";
import { formatDate } from "@/lib/format";
import { MAX_SLOTS, TIMEZONE, sameSlots, slotErrors, sortSlots, type WeeklySlot } from "@/lib/availability/slots";
import {
  AvailabilityApiError,
  BLOCK_REASON_MAX,
  addTimeOff,
  availabilityErrorCopy,
  cairoLocalToIso,
  deleteTimeOff,
  getAvailability,
  isoToCairoLocal,
  replaceWeeklySlots,
  type Availability,
  type TimeOff,
} from "@/lib/lawyer/availability";
import { WeeklySlotsEditor } from "@/components/availability/weekly-slots-editor";
import {
  Alert,
  Button,
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  ErrorState,
  PageHeader,
  PageSkeleton,
  TextField,
} from "@/components/ui";

type LoadState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "ready"; data: Availability };

/** Always Cairo time, like the inputs, whatever the browser's time zone. */
const cairoDateTime = (iso: string) => formatDate(iso, { timeStyle: "short", timeZone: TIMEZONE });

const messageOf = (err: unknown) =>
  availabilityErrorCopy[err instanceof AvailabilityApiError ? err.code : "unknown"];

export function LawyerAvailabilityEditor() {
  const { token } = useAuth();
  // A token refresh must not reload the page and wipe unsaved edits.
  const tokenRef = useRef(token);
  useEffect(() => {
    tokenRef.current = token;
  }, [token]);

  const [state, setState] = useState<LoadState>({ status: "loading" });
  const [slots, setSlots] = useState<WeeklySlot[]>([]);

  const load = useCallback(async () => {
    setState({ status: "loading" });
    try {
      const data = await getAvailability(tokenRef.current);
      setState({ status: "ready", data });
      setSlots(sortSlots(data.slots));
    } catch (err) {
      setState({ status: "error", message: messageOf(err) });
    }
  }, []);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  if (state.status === "loading") return <PageSkeleton rows={2} />;
  if (state.status === "error") {
    return (
      <>
        <PageHeader title="المواعيد والإتاحة" />
        <ErrorState title="تعذّر تحميل مواعيدك" description={state.message} onRetry={() => void load()} />
      </>
    );
  }

  const data = state.data;
  // Functional updates: a save, an add and a delete can finish in any order
  // without one putting back what another just changed.
  const updateData = (f: (d: Availability) => Availability) =>
    setState((s) => (s.status === "ready" ? { status: "ready", data: f(s.data) } : s));

  return (
    <>
      <PageHeader
        title="المواعيد والإتاحة"
        description="حدّد الأوقات التي تقبل فيها مقابلات، والأيام التي لن تكون متاحاً فيها. كل الأوقات بتوقيت القاهرة."
      />
      <div className="space-y-6">
        <WeeklyHours
          saved={data.slots}
          slots={slots}
          onChange={setSlots}
          onSaved={(saved) => {
            updateData((d) => ({ ...d, slots: saved }));
            setSlots(sortSlots(saved));
          }}
          token={tokenRef}
        />
        <TimeOffSection
          blocks={data.blocks}
          onChange={(f) => updateData((d) => ({ ...d, blocks: f(d.blocks) }))}
          token={tokenRef}
        />
      </div>
    </>
  );
}

// --- weekly hours --------------------------------------------------------------

function WeeklyHours({
  saved,
  slots,
  onChange,
  onSaved,
  token,
}: {
  saved: WeeklySlot[];
  slots: WeeklySlot[];
  onChange: (slots: WeeklySlot[]) => void;
  onSaved: (slots: WeeklySlot[]) => void;
  token: React.RefObject<string | null>;
}) {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [savedNow, setSavedNow] = useState(false);

  const problems = useMemo(() => slotErrors(slots), [slots]);
  const hasProblems = Object.keys(problems.byDay).length > 0 || problems.total !== null;
  const dirty = !sameSlots(slots, saved);

  // Warn before a reload or closing the tab with unsaved hours.
  useEffect(() => {
    if (!dirty) return;
    const warn = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  const change = (next: WeeklySlot[]) => {
    onChange(next);
    setError(null);
    setSavedNow(false);
  };

  const save = async () => {
    if (hasProblems || !dirty) return;
    setSaving(true);
    setError(null);
    try {
      onSaved((await replaceWeeklySlots(sortSlots(slots), token.current)).slots);
      setSavedNow(true);
    } catch (err) {
      setError(messageOf(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card>
      <CardHeader
        title="ساعات العمل الأسبوعية"
        description="الأوقات المعتادة التي تقبل فيها مقابلات كل أسبوع. يُرشَّح المحامي الأقرب موعداً أولاً عند تساوي التقييم."
      />
      <CardBody className="space-y-4">
        <WeeklySlotsEditor
          value={slots}
          onChange={change}
          errors={problems.byDay}
          disabled={saving}
          emptyLabel="غير متاح"
        />
        {problems.total ? <Alert tone="danger">{problems.total}</Alert> : null}
        {error ? <Alert tone="danger" title="لم تُحفظ الساعات">{error}</Alert> : null}
        {savedNow ? (
          <Alert tone="success" title="تم حفظ ساعات العمل">
            تظهر الساعات الجديدة فوراً عند ترشيحك للعملاء.
          </Alert>
        ) : null}
        <div className="flex flex-wrap items-center gap-3">
          <Button onClick={() => void save()} loading={saving} disabled={saving || !dirty || hasProblems}>
            حفظ الساعات
          </Button>
          <Button
            variant="secondary"
            onClick={() => change(sortSlots(saved))}
            disabled={saving || !dirty}
          >
            تراجع عن التغييرات
          </Button>
          <p className="text-sm text-muted">
            {dirty && !saving ? "لديك تغييرات غير محفوظة. " : ""}
            {`${slots.length} / ${MAX_SLOTS} فترة`}
          </p>
        </div>
      </CardBody>
    </Card>
  );
}

// --- time off ------------------------------------------------------------------

function TimeOffSection({
  blocks,
  onChange,
  token,
}: {
  blocks: TimeOff[];
  onChange: (update: (blocks: TimeOff[]) => TimeOff[]) => void;
  token: React.RefObject<string | null>;
}) {
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [reason, setReason] = useState("");
  const [showErrors, setShowErrors] = useState(false);
  const [adding, setAdding] = useState(false);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Cairo wall times, the same form as the inputs' values. Time off that has
  // already ended would be saved but never shown, so it is refused here; the
  // API refuses an end more than a year ahead.
  const [nowLocal] = useState(() => isoToCairoLocal(new Date().toISOString()));
  const [maxLocal] = useState(() => isoToCairoLocal(new Date(Date.now() + 364 * 86400000).toISOString()));
  const upcoming = [...blocks]
    .filter((b) => new Date(b.endAt) > new Date())
    .sort((a, b) => a.startAt.localeCompare(b.startAt));

  const formErrors: { start?: string; end?: string; reason?: string } = {};
  if (!start) formErrors.start = "اختر وقت البداية.";
  if (!end) formErrors.end = "اختر وقت النهاية.";
  else if (start && end <= start) formErrors.end = "وقت النهاية يجب أن يكون بعد البداية.";
  else if (end <= nowLocal) formErrors.end = "هذا الوقت مضى. اختر وقتاً قادماً.";
  else if (end > maxLocal) formErrors.end = "يمكن إضافة إجازة حتى سنة من اليوم فقط.";
  if ([...reason.trim()].length > BLOCK_REASON_MAX) formErrors.reason = `السبب أطول من ${BLOCK_REASON_MAX} حرف.`;
  const shown = showErrors ? formErrors : {};

  const add = async (e: React.FormEvent) => {
    e.preventDefault();
    setShowErrors(true);
    if (Object.keys(formErrors).length > 0) return;
    setAdding(true);
    setError(null);
    try {
      const block = await addTimeOff(
        cairoLocalToIso(start),
        cairoLocalToIso(end),
        reason.trim() || null,
        token.current,
      );
      onChange((current) => [...current, block]);
      setStart("");
      setEnd("");
      setReason("");
      setShowErrors(false);
    } catch (err) {
      setError(messageOf(err));
    } finally {
      setAdding(false);
    }
  };

  const remove = async (id: string) => {
    setDeleting(id);
    setError(null);
    try {
      await deleteTimeOff(id, token.current);
      onChange((current) => current.filter((b) => b.id !== id));
    } catch (err) {
      // Already gone elsewhere: drop it here too.
      if (err instanceof AvailabilityApiError && err.code === "not_found") {
        onChange((current) => current.filter((b) => b.id !== id));
      } else {
        setError(messageOf(err));
      }
    } finally {
      setDeleting(null);
    }
  };

  return (
    <Card>
      <CardHeader
        title="الإجازات والأيام غير المتاحة"
        description="مثل يوم جلسة أو إجازة. لا تُعرض عليك مواعيد في هذه الأوقات. السبب لك فقط ولا يراه العملاء."
      />
      <CardBody className="space-y-5">
        {upcoming.length === 0 ? (
          <EmptyState
            icon={<CalendarOff aria-hidden className="size-6" />}
            title="لا توجد إجازات قادمة"
            description="أضف أي وقت لن تكون متاحاً فيه."
            className="py-6"
          />
        ) : (
          <ul className="divide-y divide-border rounded-lg border border-border">
            {upcoming.map((b) => (
              <li key={b.id} className="flex flex-wrap items-center justify-between gap-3 p-3">
                <div className="min-w-0">
                  <p className="text-sm font-medium">
                    {`من ${cairoDateTime(b.startAt)} إلى ${cairoDateTime(b.endAt)}`}
                  </p>
                  {b.reason ? <p className="mt-0.5 text-sm text-muted">{b.reason}</p> : null}
                </div>
                <Button
                  variant="secondary"
                  size="sm"
                  icon={<Trash2 aria-hidden className="size-4" />}
                  loading={deleting === b.id}
                  disabled={deleting !== null}
                  onClick={() => void remove(b.id)}
                  aria-label={`حذف الإجازة من ${cairoDateTime(b.startAt)}`}
                >
                  حذف
                </Button>
              </li>
            ))}
          </ul>
        )}

        <form onSubmit={add} noValidate className="space-y-4 border-t border-border pt-5">
          <p className="text-sm font-medium">إضافة إجازة</p>
          <fieldset disabled={adding} className="grid gap-4 sm:grid-cols-2">
            <TextField
              label="من"
              type="datetime-local"
              min={nowLocal}
              step={900}
              value={start}
              onChange={(e) => setStart(e.target.value)}
              error={shown.start}
            />
            <TextField
              label="إلى"
              type="datetime-local"
              min={start || nowLocal}
              max={maxLocal}
              step={900}
              value={end}
              onChange={(e) => setEnd(e.target.value)}
              error={shown.end}
            />
            <div className="sm:col-span-2">
              <TextField
                label="السبب (اختياري)"
                hint="مثل: جلسة في المحكمة، إجازة. لا يراه العملاء."
                value={reason}
                maxLength={BLOCK_REASON_MAX}
                onChange={(e) => setReason(e.target.value)}
                error={shown.reason}
              />
            </div>
          </fieldset>
          {error ? <Alert tone="danger">{error}</Alert> : null}
          <Button type="submit" loading={adding} disabled={adding}>
            إضافة الإجازة
          </Button>
        </form>
      </CardBody>
    </Card>
  );
}
