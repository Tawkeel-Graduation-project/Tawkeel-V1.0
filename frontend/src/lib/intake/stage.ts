import type { Tone } from "@/components/ui";
import type { Intake, IntakePhase } from "./api";
import { intakePhaseLabel } from "./copy";
import { REQUEST_STATUS_TONES, requestStatusMessage, type RequestStatus } from "@/lib/requests/status";

/**
 * The stage shown on the request page (SCRUM-608).
 *
 * Before anything is sent it follows the intake phase (collecting →
 * reviewing → approved). Once the approved summary is sent, the phase stays
 * APPROVED, so from then on the latest request's status decides the stage:
 * sent → accepted / declined. After a decline the client can send to another
 * lawyer; the new request becomes the latest one and the stage is "sent" again.
 * A request the platform declined (SCRUM-550) is never shown as the lawyer's "no".
 */
export interface IntakeStage {
  /** Intake phase, or `request:<status>` once a request exists. */
  key: string;
  label: string;
  tone: Tone;
}

export const REQUEST_STAGE_LABELS: Record<RequestStatus, string> = {
  sent: "أُرسل الطلب إلى المحامي",
  pending: "أُرسل الطلب إلى المحامي",
  accepted: "قبل المحامي الطلب",
  declined: "اعتذر المحامي عن الطلب",
  expired: "انتهت مهلة رد المحامي",
  cancelled: "أُلغي الطلب",
};

export function intakeStage(intake: Pick<Intake, "phase" | "request">): IntakeStage | null {
  if (intake.request) {
    const { status, declinedBySystem } = intake.request;
    const label =
      status === "declined" && declinedBySystem ? "المحامي لم يعد متاحًا" : REQUEST_STAGE_LABELS[status];
    return { key: `request:${status}`, label, tone: REQUEST_STATUS_TONES[status] };
  }
  if (!intake.phase) return null;
  return { key: intake.phase, label: intakePhaseLabel[intake.phase], tone: "primary" };
}

/** Shown next to the stage until a request is sent. */
export const BEFORE_SENDING_NOTE = "لن يُرسل أي شيء إلى محامٍ قبل أن تراجع الملخّص وتوافق عليه.";

/**
 * The short note next to the stage. Before sending it promises that nothing
 * leaves without approval; once a request exists that promise is stale, so
 * the note says what the request's status means instead.
 */
export function intakeStageNote(intake: Pick<Intake, "request">): string {
  return intake.request ? requestStatusMessage(intake.request) : BEFORE_SENDING_NOTE;
}

const PHASE_DESCRIPTIONS: Record<IntakePhase, string> = {
  INTAKE: "نجمع الآن معلومات قضيتك لتجهيز طلب واضح للمحامي.",
  SUMMARY_REVIEW: "راجع ملخص قضيتك وعدّل ما يلزم، ثم وافق عليه.",
  APPROVED: "ملخص قضيتك جاهز. اختر المحامي الذي تريد إرسال الطلب إليه.",
};

const REQUEST_DESCRIPTIONS: Record<RequestStatus, string> = {
  sent: "يمكنك متابعة حالة طلبك من هذه الصفحة.",
  pending: "يمكنك متابعة حالة طلبك من هذه الصفحة.",
  accepted: "يمكنك الرجوع إلى تفاصيل طلبك من هذه الصفحة.",
  declined: "يمكنك إرسال الملخص نفسه إلى محامٍ آخر.",
  expired: "يمكنك إرسال الملخص نفسه إلى محامٍ آخر.",
  cancelled: "يمكنك الرجوع إلى تفاصيل طلبك من هذه الصفحة.",
};

/**
 * The line under the page title: what the client can do at this stage. It
 * follows the same order as the badge, so it never says we are still
 * collecting information after the summary is approved or sent.
 */
export function intakeStageDescription(intake: Pick<Intake, "phase" | "request">): string {
  if (intake.request) return REQUEST_DESCRIPTIONS[intake.request.status];
  return PHASE_DESCRIPTIONS[intake.phase ?? "INTAKE"];
}
