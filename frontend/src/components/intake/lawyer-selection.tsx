"use client";

import { useCallback, useEffect, useState } from "react";
import { CheckCircle2, ListOrdered, RotateCcw, Send, Sparkles, UserRound } from "lucide-react";
import {
  declinedLawyerIds,
  getIntake,
  IntakeError,
  listLawyers,
  matchIntakeLawyers,
  sendIntakeToLawyer,
  type Intake,
  type LawyerMatches,
  type MatchedLawyer,
} from "@/lib/intake/api";
import { intakeErrorMessage } from "@/lib/intake/copy";
import { ActivityTimeline } from "@/components/audit/activity-timeline";
import { LegalTextDetails, useLegalText } from "@/components/legal/legal-text";
import { NICHE_LABELS } from "@/lib/intake/fields";
import {
  Alert,
  Badge,
  Button,
  ButtonLink,
  Card,
  CardBody,
  CardHeader,
  ErrorState,
  LoadingState,
} from "@/components/ui";
import { cn } from "@/lib/cn";
import {
  canChooseAnotherLawyer,
  requestStatusLabel,
  requestStatusMessage,
  type RequestStatus,
} from "@/lib/requests/status";
import { RequestStatusBadge, formatRequestDate } from "@/components/requests/request-status-badge";
import { VerifiedBadge } from "@/components/lawyer/verified-badge";

const STATUS_ALERT_TONES: Record<RequestStatus, "info" | "success" | "danger" | "warning"> = {
  sent: "info",
  pending: "info",
  accepted: "success",
  declined: "danger",
  expired: "warning",
  cancelled: "warning",
};

interface LawyerSelectionProps {
  intake: Intake;
  token: string | null;
  onChange: (intake: Intake) => void;
}

type LoadState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "success"; matches: LawyerMatches | null; names: Map<string, string> };

/**
 * SCRUM-345: after the client approves the summary, they pick one lawyer from
 * a simple list (January: the seeded, verified lawyers) and send the request.
 *
 * Only the lawyer id is sent; the server attaches the approved summary
 * (SCRUM-344) and sets the status to SENT (SCRUM-346).
 * Once sent, it shows the request's current status (SCRUM-349). If the lawyer
 * declines, the client may choose another lawyer (lawyers who declined are
 * hidden); that creates a new request with the same approved summary.
 */
export function LawyerSelection({ intake, token, onChange }: LawyerSelectionProps) {
  const [state, setState] = useState<LoadState>({ status: "loading" });
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  /** After a decline: the client chose to pick another lawyer. */
  const [choosingAgain, setChoosingAgain] = useState(false);
  // SCRUM-559: each send is its own consent to share, named for the lawyer.
  const shareText = useLegalText("share_summary", !intake.request || choosingAgain);
  const [agreed, setAgreed] = useState(false);

  // The ranked list is only needed while choosing. Fetched again each time
  // the client chooses again, so the server re-ranks without whoever declined.
  const listing = !intake.request || choosingAgain;
  const load = useCallback(async () => {
    setState({ status: "loading" });
    // The ranked list leaves out lawyers who declined; the plain list still
    // names them, and the lawyer the request went to. Names are optional: if
    // they fail, the ranked list still shows.
    const [matches, all] = await Promise.allSettled([
      listing ? matchIntakeLawyers(intake.id, token) : Promise.resolve(null),
      listLawyers(token),
    ]);
    if (matches.status === "rejected") {
      setState({ status: "error", message: intakeErrorMessage(matches.reason) });
      return;
    }
    const names = new Map(all.status === "fulfilled" ? all.value.map((l) => [l.id, l.fullName]) : []);
    setState({ status: "success", matches: matches.value, names });
  }, [intake.id, token, listing]);

  useEffect(() => {
    // Fetch on mount and whenever the session changes.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  // Lawyers who already declined this intake are not offered again. The server
  // leaves them out too; this also covers a decline after the list loaded.
  // The order is the server's (SCRUM-611): never re-sorted here.
  const declined = declinedLawyerIds(intake);
  const matches = state.status === "success" ? state.matches : null;
  const lawyers = matches ? matches.lawyers.filter((l) => !declined.includes(l.id)) : [];
  const notes = matches ? matches.notes : [];
  const nameOf = (lawyerId: string) =>
    state.status === "success"
      ? (state.names.get(lawyerId) ?? matches?.lawyers.find((l) => l.id === lawyerId)?.fullName)
      : undefined;
  const selected = lawyers.find((l) => l.id === selectedId) ?? null;

  function select(lawyerId: string) {
    setSelectedId(lawyerId);
    setAgreed(false); // the consent names the lawyer
  }

  async function send() {
    if (!selected || !agreed || shareText.state.status !== "success") return;
    setSending(true);
    setError(null);
    try {
      onChange(await sendIntakeToLawyer(intake.id, selected.id, shareText.state.text.version, token));
      setChoosingAgain(false);
      setSelectedId(null);
      setAgreed(false);
    } catch (err) {
      const code = err instanceof IntakeError ? err.code : "unknown";
      setError(intakeErrorMessage(err));
      if (code === "stale_consent") {
        setAgreed(false);
        void shareText.reload();
      } else if (code === "conflict") {
        // Already sent (e.g. from another tab): show what is stored.
        try {
          onChange(await getIntake(intake.id, token));
        } catch {
          /* keep the current view */
        }
      } else if (code === "lawyer_unavailable") {
        setSelectedId(null);
        void load();
      }
    } finally {
      setSending(false);
    }
  }

  const header = (
    <CardHeader
      title={
        <span className="inline-flex items-center gap-2">
          <UserRound aria-hidden className="size-4 text-vivid" />
          اختيار المحامي
        </span>
      }
      description={
        intake.request && !choosingAgain
          ? "أُرسل طلبك. تظهر هنا حالته الحالية."
          : choosingAgain
            ? "اختر محامياً آخر. سيُرسل إليه الملخص نفسه الذي وافقت عليه."
            : "اختر محامياً واحداً لإرسال ملخصك الموافق عليه إليه."
      }
      action={intake.request && !choosingAgain ? <RequestStatusBadge status={intake.request.status} label={requestStatusLabel(intake.request)} /> : null}
    />
  );

  // Already sent: show where it went and its current status (SCRUM-349).
  if (intake.request && !choosingAgain) {
    const request = intake.request;
    const lawyerName = nameOf(request.lawyerId) ?? "المحامي الذي اخترته";
    const canChooseAnother = canChooseAnotherLawyer(request.status);

    const refresh = async () => {
      setRefreshing(true);
      try {
        onChange(await getIntake(intake.id, token));
      } catch {
        /* keep the current view */
      } finally {
        setRefreshing(false);
      }
    };

    return (
      <Card id="lawyer-selection" className="mt-4">
        {header}
        <CardBody className="space-y-3">
          <Alert tone={STATUS_ALERT_TONES[request.status]} title={`طلبك إلى ${lawyerName}: ${requestStatusLabel(request)}`}>
            {requestStatusMessage(request)}
            {request.status === "declined" && request.declineReason ? (
              <span className="mt-1 block">
                <span className="font-semibold">سبب الاعتذار: </span>
                <span dir="auto">{request.declineReason}</span>
              </span>
            ) : null}
          </Alert>
          <p className="text-xs text-muted">
            أُرسل في {formatRequestDate(request.createdAt)}
            {request.respondedAt ? <> · الرد في {formatRequestDate(request.respondedAt)}</> : null}
          </p>
          <ActivityTimeline target={{ requestId: request.id }} refreshKey={request.status} />
          <div className="flex flex-wrap items-center justify-end gap-2">
            <div className="flex flex-wrap gap-2">
              <ButtonLink href="/client/requests" variant="ghost" size="sm">
                كل طلباتي
              </ButtonLink>
              {canChooseAnother ? (
                <Button
                  size="sm"
                  icon={<UserRound aria-hidden className="size-3.5" />}
                  onClick={() => {
                    setError(null);
                    setSelectedId(null);
                    setChoosingAgain(true);
                  }}
                >
                  اختيار محامٍ آخر
                </Button>
              ) : null}
              <Button
                variant="secondary"
                size="sm"
                loading={refreshing}
                icon={<RotateCcw aria-hidden className="size-3.5" />}
                onClick={() => void refresh()}
              >
                تحديث الحالة
              </Button>
            </div>
          </div>
        </CardBody>
      </Card>
    );
  }

  return (
    <Card id="lawyer-selection" className="mt-4">
      {header}
      <CardBody className="space-y-4">
        {choosingAgain && declined.length > 0 ? (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-surface-muted px-3 py-2 text-sm">
            <span className="text-muted">
              لن يظهر في القائمة من اعتذر عن طلبك:{" "}
              <span dir="auto">{declined.map((id) => nameOf(id) ?? "محامٍ").join("، ")}</span>
            </span>
            <Button variant="ghost" size="sm" onClick={() => setChoosingAgain(false)} disabled={sending}>
              رجوع
            </Button>
          </div>
        ) : null}

        {state.status === "loading" ? (
          <LoadingState label="جارٍ تحميل قائمة المحامين…" className="py-8" />
        ) : state.status === "error" ? (
          <ErrorState title="تعذّر تحميل قائمة المحامين" description={state.message} onRetry={load} />
        ) : lawyers.length === 0 ? (
          <Alert tone="info" title={choosingAgain ? "لا يوجد محامون آخرون متاحون حالياً" : "لا يوجد محامون متاحون حالياً"}>
            {notes.length > 0 ? notes.map((n) => <span key={n.code} className="block">{n.messageAr}</span>) : null}
            حاول مرة أخرى لاحقاً.
          </Alert>
        ) : (
          <>
            {matches ? (
              <p className="flex items-start gap-2 text-sm text-muted">
                <ListOrdered aria-hidden className="mt-0.5 size-4 shrink-0 text-vivid" />
                <span>{matches.rankingRule}</span>
              </p>
            ) : null}
            {notes.map((n) => (
              <Alert key={n.code} tone="info">
                {n.messageAr}
              </Alert>
            ))}
            {/* A radio group, not a list: the rank number on each card shows the order. */}
            <div role="radiogroup" aria-label="المحامون المقترحون بالترتيب" className="grid gap-3 sm:grid-cols-2">
              {lawyers.map((lawyer, index) => (
                <LawyerCard
                  key={lawyer.id}
                  lawyer={lawyer}
                  rank={index + 1}
                  selected={lawyer.id === selectedId}
                  disabled={sending}
                  onSelect={() => select(lawyer.id)}
                />
              ))}
            </div>
          </>
        )}

        {error ? (
          <Alert tone="danger" title="لم يتم الإرسال">
            {error}
          </Alert>
        ) : null}

        {state.status === "success" && lawyers.length > 0 ? (
          <div className="space-y-3 border-t border-border pt-4">
            {selected ? (
              <>
                <label className="flex cursor-pointer items-start gap-2.5 text-sm">
                  <input
                    type="checkbox"
                    checked={agreed}
                    disabled={sending || shareText.state.status !== "success"}
                    onChange={(e) => setAgreed(e.target.checked)}
                    className="mt-0.5 size-4 shrink-0 accent-primary"
                  />
                  <span>
                    أوافق على إرسال ملخصي الموافق عليه إلى <span dir="auto">{selected.fullName}</span>.
                    <span className="block text-xs text-muted">
                      إذا قبل طلبك، سيرى اسمك وبريدك الإلكتروني ليتواصل معك. تُسجَّل موافقتك مع كل إرسال.
                    </span>
                  </span>
                </label>
                <LegalTextDetails doc="share_summary" state={shareText.state} className="ms-6.5" />
                {shareText.state.status === "error" ? (
                  <Alert tone="danger" title="تعذّر تحميل نص الموافقة">
                    لا يمكن الإرسال قبل قراءته.{" "}
                    <button
                      type="button"
                      className="font-semibold underline underline-offset-2"
                      onClick={() => void shareText.reload()}
                    >
                      إعادة المحاولة
                    </button>
                  </Alert>
                ) : null}
              </>
            ) : (
              <p className="text-sm text-muted">اختر محامياً من القائمة أولاً.</p>
            )}
            <div className="flex justify-end">
            <Button
              onClick={() => void send()}
              loading={sending}
              disabled={!selected || !agreed || shareText.state.status !== "success"}
              icon={<Send aria-hidden className="size-4" />}
            >
              {selected ? `إرسال الطلب إلى ${selected.fullName}` : "إرسال الطلب"}
            </Button>
            </div>
          </div>
        ) : null}
      </CardBody>
    </Card>
  );
}

function LawyerCard({
  lawyer,
  rank,
  selected,
  disabled,
  onSelect,
}: {
  lawyer: MatchedLawyer;
  rank: number;
  selected: boolean;
  disabled: boolean;
  onSelect: () => void;
}) {
  return (
    <button
      type="button"
      role="radio"
      aria-checked={selected}
      disabled={disabled}
      onClick={onSelect}
      data-lawyer={lawyer.id}
      className={cn(
        "flex h-full flex-col gap-2 rounded-xl border p-4 text-start transition",
        "focus:outline-none focus-visible:ring-2 focus-visible:ring-ring/40 disabled:opacity-60",
        selected
          ? "border-primary bg-primary-soft/50 ring-1 ring-primary"
          : "border-border bg-surface hover:border-vivid/50",
      )}
    >
      <span className="flex items-start justify-between gap-2">
        <span className="flex flex-wrap items-baseline gap-2">
          <span className="text-xs font-semibold tabular-nums text-muted" aria-label={`الترتيب ${rank}`}>
            {rank}.
          </span>
          <span className="font-semibold text-foreground" dir="auto">
            {lawyer.fullName}
          </span>
          {lawyer.verified ? <VerifiedBadge className="self-center" /> : null}
        </span>
        {selected ? <CheckCircle2 aria-hidden className="size-5 shrink-0 text-primary" /> : null}
      </span>

      <span className="flex items-start gap-1.5 text-sm text-foreground">
        <Sparkles aria-hidden className="mt-0.5 size-3.5 shrink-0 text-vivid" />
        <span>
          <span className="sr-only">سبب الاقتراح: </span>
          {lawyer.explanation}
        </span>
      </span>

      {lawyer.niches.length > 0 ? (
        <span className="flex flex-wrap gap-1.5">
          {lawyer.niches.map((n) => (
            <Badge key={n} tone="neutral">
              {NICHE_LABELS[n] ?? n}
            </Badge>
          ))}
        </span>
      ) : null}

      {/* City, fees, years and rating are in the line above: not repeated. */}
      {lawyer.bio ? (
        <span className="line-clamp-2 text-sm text-muted" dir="auto">
          {lawyer.bio}
        </span>
      ) : null}
    </button>
  );
}
