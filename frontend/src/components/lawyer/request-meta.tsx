import { AlertTriangle } from "lucide-react";
import { Badge } from "@/components/ui";
import type { LawyerRequestStatus } from "@/lib/requests/status";
import type { LawyerRequest } from "@/lib/lawyer/api";
import { summaryValue } from "@/lib/lawyer/api";

/** What each status means for the lawyer, in one sentence. */
export const LAWYER_STATUS_HINT: Record<LawyerRequestStatus, string> = {
  sent: "بانتظار ردك.",
  pending: "بانتظار ردك.",
  accepted: "قبلت هذا الطلب.",
  declined: "اعتذرت عن هذا الطلب.",
  expired: "انتهت مهلة الرد على هذا الطلب.",
  cancelled: "ألغى العميل هذا الطلب.",
  closed: "أغلقت المنصة هذا الطلب.",
};

/** A red badge for urgent requests, so they stand out in the inbox. */
export function UrgentBadge({ request }: { request: LawyerRequest }) {
  if (summaryValue(request.summary, "urgency") !== "urgent") return null;
  return (
    <Badge tone="danger">
      <AlertTriangle aria-hidden className="size-3" />
      عاجل
    </Badge>
  );
}
