import { Badge } from "@/components/ui";
import type { Intake } from "@/lib/intake/api";
import { intakeStage } from "@/lib/intake/stage";

/** The request page's current stage: intake phase, then the request's status (SCRUM-608). */
export function IntakeStageBadge({ intake }: { intake: Pick<Intake, "phase" | "request"> }) {
  const stage = intakeStage(intake);
  if (!stage) return null;
  return (
    <Badge tone={stage.tone} data-stage={stage.key}>
      <span aria-hidden className="size-1.5 rounded-full bg-current" />
      {stage.label}
    </Badge>
  );
}
