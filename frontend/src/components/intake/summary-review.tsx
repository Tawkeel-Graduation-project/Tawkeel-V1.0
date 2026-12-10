"use client";

import { useId, useMemo, useState } from "react";
import { AlertTriangle, BookOpen, CheckCircle2, ClipboardCheck, Pencil, ShieldCheck } from "lucide-react";
import {
  approveIntakeSummary,
  getIntake,
  IntakeError,
  normalizeSummaryValue,
  OVERVIEW_MAX_LENGTH,
  REVIEW_KEYS,
  reviewMaxLength,
  SUMMARY_MAX_LENGTH,
  summaryValues,
  updateIntakeSummary,
  type CitedArticle,
  type Intake,
  type IntakeSummaryValues,
  type SummaryFlag,
} from "@/lib/intake/api";
import { intakeErrorCopy } from "@/lib/intake/copy";
import {
  ALL_FIELDS,
  FIELD_LABELS,
  NICHE_LABELS,
  OPTIONAL_FIELDS,
  URGENCY_LABELS,
  displayValue,
  type IntakeFieldKey,
} from "@/lib/intake/fields";
import { Alert, Badge, Button, Card, CardBody, CardHeader, TextArea, TextField } from "@/components/ui";
import { WeeklySlotsEditor } from "@/components/availability/weekly-slots-editor";
import { sameSlots, slotErrors, slotText, sortSlots, type WeeklySlot } from "@/lib/availability/slots";
import { LegalTextDetails, useLegalText } from "@/components/legal/legal-text";
import { cn } from "@/lib/cn";

interface SummaryReviewProps {
  intake: Intake;
  token: string | null;
  onChange: (intake: Intake) => void;
}

/** Fields edited with a dropdown (fixed keys) instead of free text. */
const SELECT_OPTIONS: Partial<Record<IntakeFieldKey, Record<string, string>>> = {
  niche: NICHE_LABELS,
  urgency: URGENCY_LABELS,
};

/** Fields that get a multi-line box when editing. */
const LONG_FIELDS: IntakeFieldKey[] = ["facts", "parties", "key_dates", "documents", "deadlines"];

const NOT_PROVIDED = "غير مذكور";

/**
 * SCRUM-341: the client reviews the summary the intake agent built, edits any
 * field, and explicitly approves it. Nothing reaches a lawyer before approval
 * (enforced on the server by SCRUM-342/343; this screen only asks for it).
 *
 * SCRUM-338 adds an editable overview paragraph (generated for the lawyer)
 * and the legal articles the assistant cited in the chat (read-only, copied).
 *
 * Rules:
 * - Values the client did not give are shown as "غير مذكور", never guessed.
 * - Approval sends the exact values shown, so it is disabled while editing.
 * - Once approved, the summary is read-only here.
 * - SCRUM-379: besides the free-text preferred times, the client can pick
 *   weekly time ranges (Cairo time). Optional; approval sends them too.
 *
 * Mount with a `key` that changes when the saved summary changes, so the
 * draft resets to the server's values without an effect.
 */
export function SummaryReview({ intake, token, onChange }: SummaryReviewProps) {
  const saved = useMemo(() => summaryValues(intake), [intake]);
  const approved = intake.approvedAt !== null;

  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState<IntakeSummaryValues>(saved);
  const savedTimes = intake.preferredTimesStructured;
  const [draftTimes, setDraftTimes] = useState<WeeklySlot[]>(savedTimes);
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState<"save" | "approve" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const confirmId = useId();
  // SCRUM-559: the second consent (C13), to share the summary with a lawyer.
  const shareText = useLegalText("share_summary", !approved);

  const changed = REVIEW_KEYS.filter((k) => normalizeSummaryValue(draft[k]) !== saved[k]);
  const tooLong = REVIEW_KEYS.filter((k) => (draft[k] ?? "").trim().length > reviewMaxLength(k));
  const timesChanged = !sameSlots(draftTimes, savedTimes);
  const timeProblems = slotErrors(draftTimes);
  const badTimes = Object.keys(timeProblems.byDay).length > 0 || timeProblems.total !== null;
  const articles = intake.caseSummary?.citedArticles ?? [];
  // SCRUM-339: values we couldn't match to the client's words. Shown only
  // before approval; they never block it and never reach the lawyer.
  const flags = approved ? {} : intake.summaryFlags;
  const flaggedCount = Object.keys(flags).length;

  async function handleFailure(err: unknown) {
    const code = err instanceof IntakeError ? err.code : "unknown";
    setError(intakeErrorCopy[code]);
    if (code === "stale_consent") {
      setConfirmed(false);
      void shareText.reload();
    } else if (code === "conflict") {
      // Someone (or another tab) changed it: show the latest saved version.
      try {
        onChange(await getIntake(intake.id, token));
      } catch {
        /* keep the current view */
      }
    }
  }

  async function save() {
    if (changed.length === 0 && !timesChanged) {
      setEditing(false);
      return;
    }
    setBusy("save");
    setError(null);
    try {
      const patch = Object.fromEntries(changed.map((f) => [f, normalizeSummaryValue(draft[f])]));
      onChange(
        await updateIntakeSummary(intake.id, patch, token, timesChanged ? sortSlots(draftTimes) : undefined),
      );
      setEditing(false);
      setConfirmed(false); // approving again is about the new version
    } catch (err) {
      await handleFailure(err);
    } finally {
      setBusy(null);
    }
  }

  function cancel() {
    setDraft(saved);
    setDraftTimes(savedTimes);
    setEditing(false);
    setError(null);
  }

  async function approve() {
    if (shareText.state.status !== "success") return;
    setBusy("approve");
    setError(null);
    try {
      onChange(await approveIntakeSummary(intake.id, saved, savedTimes, shareText.state.text.version, token));
    } catch (err) {
      await handleFailure(err);
    } finally {
      setBusy(null);
    }
  }

  const canApprove =
    !approved && !editing && confirmed && busy === null && shareText.state.status === "success";

  return (
    <Card id="summary-review" className="mt-4" data-approved={approved || undefined}>
      <CardHeader
        title={
          <span className="inline-flex items-center gap-2">
            <ClipboardCheck aria-hidden className="size-4 text-vivid" />
            ملخص طلبك
          </span>
        }
        description={
          approved
            ? "هذا هو الملخص الذي وافقت عليه."
            : "راجع ما سيراه المحامي عنك. يمكنك تعديل أي معلومة قبل الموافقة."
        }
        action={
          approved ? (
            <Badge tone="success">
              <CheckCircle2 aria-hidden className="size-3" />
              تمت الموافقة
            </Badge>
          ) : !editing ? (
            <Button
              size="sm"
              variant="secondary"
              icon={<Pencil aria-hidden className="size-3.5" />}
              onClick={() => {
                setDraft(saved);
                setDraftTimes(savedTimes);
                setEditing(true);
              }}
            >
              تعديل
            </Button>
          ) : null
        }
      />

      <CardBody className="space-y-4">
        {flaggedCount > 0 && !editing ? (
          <Alert tone="warning" title="راجع المعلومات المعلَّمة">
            لم نتمكن من مطابقة {flaggedCount === 1 ? "معلومة واحدة" : `${flaggedCount} معلومات`} مع ما كتبته.
            صحّحها بالتعديل إن كانت خاطئة، أو اتركها كما هي إن كانت صحيحة.
          </Alert>
        ) : null}

        {editing ? (
          <TextArea
            label="نبذة عن طلبك (يقرؤها المحامي أولاً)"
            value={draft.overview ?? ""}
            onChange={(e) => setDraft((d) => ({ ...d, overview: e.target.value }))}
            disabled={busy !== null}
            error={
              (draft.overview ?? "").trim().length > OVERVIEW_MAX_LENGTH
                ? `الحد الأقصى ${OVERVIEW_MAX_LENGTH} حرفاً.`
                : undefined
            }
            hint="اتركه فارغاً إن لم ترغب في إرسال نبذة."
            placeholder={NOT_PROVIDED}
          />
        ) : saved.overview === null && !flags.overview?.length ? null : (
          // Hidden when empty; the client can still write one with «تعديل».
          <div data-field="overview" className="rounded-xl border border-border bg-surface-muted/40 p-3">
            <p className="text-xs font-semibold text-muted">نبذة عن طلبك (يقرؤها المحامي أولاً)</p>
            <p
              className={cn(
                "mt-1 whitespace-pre-wrap break-words text-sm leading-relaxed",
                saved.overview === null ? "italic text-muted" : "text-foreground",
              )}
            >
              {saved.overview ?? NOT_PROVIDED}
            </p>
            <FlagNotes flags={flags.overview} />
          </div>
        )}

        {editing ? (
          <div className="grid gap-4 sm:grid-cols-2">
            {ALL_FIELDS.map((f) => (
              <div key={f} className={cn(LONG_FIELDS.includes(f) && "sm:col-span-2")}>
                <FieldEditor
                  field={f}
                  value={draft[f] ?? ""}
                  onChange={(value) => setDraft((d) => ({ ...d, [f]: value }))}
                  disabled={busy !== null}
                />
              </div>
            ))}
            <fieldset className="space-y-2 sm:col-span-2">
              <legend className="text-sm font-medium">الأوقات المناسبة لك كل أسبوع (اختياري)</legend>
              <p className="text-xs text-muted">
                اختر الأيام والساعات التي تناسبك لمقابلة المحامي، بتوقيت القاهرة. تساعدنا في ترشيح محامٍ متاح في
                وقتك.
              </p>
              <WeeklySlotsEditor
                value={draftTimes}
                onChange={setDraftTimes}
                errors={timeProblems.byDay}
                disabled={busy !== null}
                emptyLabel="لم تحدد وقتاً"
              />
              {timeProblems.total ? <p className="text-sm text-danger">{timeProblems.total}</p> : null}
            </fieldset>
          </div>
        ) : (
          <dl className="grid gap-x-6 gap-y-3 sm:grid-cols-2">
            {ALL_FIELDS.map((f) => (
              <div key={f} data-field={f} className={cn("min-w-0", LONG_FIELDS.includes(f) && "sm:col-span-2")}>
                <dt className="text-xs font-semibold text-muted">
                  {FIELD_LABELS[f]}
                  {OPTIONAL_FIELDS.includes(f) ? <span className="ms-1 font-normal">(اختياري)</span> : null}
                </dt>
                <dd
                  className={cn(
                    "mt-0.5 whitespace-pre-wrap break-words text-sm leading-relaxed",
                    saved[f] === null ? "italic text-muted" : "text-foreground",
                  )}
                >
                  {saved[f] === null ? NOT_PROVIDED : displayValue(f, saved[f])}
                </dd>
                <FlagNotes flags={flags[f]} />
              </div>
            ))}
            {savedTimes.length > 0 ? (
              <div data-field="preferred_times_structured" className="min-w-0 sm:col-span-2">
                <dt className="text-xs font-semibold text-muted">الأوقات المناسبة كل أسبوع (بتوقيت القاهرة)</dt>
                <dd className="mt-1">
                  <ul className="flex flex-wrap gap-1.5">
                    {sortSlots(savedTimes).map((s) => (
                      <li key={`${s.weekday}-${s.start}`}>
                        <Badge tone="neutral">{slotText(s)}</Badge>
                      </li>
                    ))}
                  </ul>
                </dd>
              </div>
            ) : null}
          </dl>
        )}

        {articles.length > 0 ? <CitedArticles articles={articles} /> : null}

        {error ? (
          <Alert tone="danger" title="لم تكتمل العملية">
            {error}
          </Alert>
        ) : null}

        {editing ? (
          <div className="flex flex-wrap items-center justify-end gap-2 border-t border-border pt-4">
            <Button variant="ghost" onClick={cancel} disabled={busy !== null}>
              إلغاء
            </Button>
            <Button onClick={() => void save()} loading={busy === "save"} disabled={tooLong.length > 0 || badTimes}>
              حفظ التعديلات
            </Button>
          </div>
        ) : approved ? (
          <Alert tone="success" title="تمت الموافقة على الملخص">
            لن يطّلع أي محامٍ إلا على هذا الملخص كما وافقت عليه. الخطوة التالية:{" "}
            <a href="#lawyer-selection" className="font-semibold text-primary underline underline-offset-2">
              اختيار المحامي
            </a>
            .
          </Alert>
        ) : (
          <div className="space-y-3 border-t border-border pt-4">
            <label htmlFor={confirmId} className="flex cursor-pointer items-start gap-2.5 text-sm">
              <input
                id={confirmId}
                type="checkbox"
                checked={confirmed}
                onChange={(e) => setConfirmed(e.target.checked)}
                disabled={shareText.state.status !== "success"}
                className="mt-0.5 size-4 shrink-0 accent-primary"
              />
              <span>
                راجعت الملخص، وأوافق على مشاركته مع المحامي الذي سأختاره، كما هو موضّح في نص الموافقة.
                <span className="block text-xs text-muted">
                  لن يُرسل أي شيء إلى محامٍ قبل موافقتك، وتُسجَّل موافقتك.
                </span>
              </span>
            </label>
            <LegalTextDetails doc="share_summary" state={shareText.state} className="ms-6.5" />
            {shareText.state.status === "error" ? (
              <Alert tone="danger" title="تعذّر تحميل نص الموافقة">
                لا يمكن الموافقة قبل قراءته.{" "}
                <button
                  type="button"
                  className="font-semibold underline underline-offset-2"
                  onClick={() => void shareText.reload()}
                >
                  إعادة المحاولة
                </button>
              </Alert>
            ) : null}
            <div className="flex justify-end">
              <Button
                onClick={() => void approve()}
                loading={busy === "approve"}
                disabled={!canApprove}
                icon={<ShieldCheck aria-hidden className="size-4" />}
              >
                الموافقة على الملخص
              </Button>
            </div>
          </div>
        )}
      </CardBody>
    </Card>
  );
}

function flagText(flag: SummaryFlag): string {
  switch (flag.issue) {
    case "unsupported_number":
      return `فيه رقم أو تاريخ لم نجده في كلامك${flag.detail ? ` (${flag.detail})` : ""}، راجعه.`;
    case "unsupported_month":
      return `فيه شهر لم نجده في كلامك${flag.detail ? ` (${flag.detail})` : ""}، راجعه.`;
    case "mismatch":
      return "قد لا يطابق ما قلته، راجعه.";
    default:
      return "لم نجد هذا في كلامك، راجعه.";
  }
}

/** Per-field notes from checking the summary against the client's words. */
function FlagNotes({ flags }: { flags: SummaryFlag[] | undefined }) {
  if (!flags?.length) return null;
  return (
    <ul data-flagged className="mt-1 space-y-0.5">
      {flags.map((flag, i) => (
        <li key={i} className="flex items-start gap-1.5 text-xs text-warning">
          <AlertTriangle aria-hidden className="mt-0.5 size-3 shrink-0" />
          {flagText(flag)}
        </li>
      ))}
    </ul>
  );
}

function articleLabel(a: CitedArticle): string | null {
  if (!a.articleNumber) return a.title;
  return /^ال?مادة/.test(a.articleNumber) ? a.articleNumber : `المادة ${a.articleNumber}`;
}

/** Copied from the assistant's answers in the chat; not editable, not advice. */
function CitedArticles({ articles }: { articles: CitedArticle[] }) {
  return (
    <section aria-labelledby="cited-articles" className="space-y-2 border-t border-border pt-4">
      <h3 id="cited-articles" className="inline-flex items-center gap-2 text-xs font-semibold text-muted">
        <BookOpen aria-hidden className="size-3.5" />
        مواد قانونية أشار إليها المساعد في محادثتك
      </h3>
      <ul className="flex flex-wrap gap-1.5">
        {articles.map((a, i) => (
          <li key={i}>
            <Badge tone="neutral">
              {[a.sourceName, articleLabel(a)].filter(Boolean).join(" – ")}
            </Badge>
          </li>
        ))}
      </ul>
      <p className="text-xs text-muted">
        تُرسل للمحامي للاطلاع فقط كما وردت في المحادثة، وليست رأياً قانونياً؛ المحامي هو من يحدد ما ينطبق على حالتك.
      </p>
    </section>
  );
}

function FieldEditor({
  field,
  value,
  onChange,
  disabled,
}: {
  field: IntakeFieldKey;
  value: string;
  onChange: (value: string) => void;
  disabled: boolean;
}) {
  const label = FIELD_LABELS[field] + (OPTIONAL_FIELDS.includes(field) ? " (اختياري)" : "");
  const max = SUMMARY_MAX_LENGTH[field];
  const over = value.trim().length > max;
  const error = over ? `الحد الأقصى ${max} حرفاً.` : undefined;
  const hint = "اتركه فارغاً إن لم ترغب في ذكره.";
  const options = SELECT_OPTIONS[field];
  const selectId = useId();

  if (options) {
    return (
      <div className="space-y-1.5">
        <label htmlFor={selectId} className="block text-sm font-medium">
          {label}
        </label>
        <select
          id={selectId}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          disabled={disabled}
          className="h-10 w-full rounded-lg border border-border bg-surface px-3 text-sm text-foreground transition-colors focus:outline-none focus:ring-2 focus:ring-ring/40 disabled:opacity-60"
        >
          <option value="">{NOT_PROVIDED}</option>
          {Object.entries(options).map(([key, text]) => (
            <option key={key} value={key}>
              {text}
            </option>
          ))}
        </select>
      </div>
    );
  }

  return LONG_FIELDS.includes(field) ? (
    <TextArea
      label={label}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      disabled={disabled}
      error={error}
      hint={hint}
      placeholder={NOT_PROVIDED}
    />
  ) : (
    <TextField
      label={label}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      disabled={disabled}
      error={error}
      hint={hint}
      placeholder={NOT_PROVIDED}
    />
  );
}
