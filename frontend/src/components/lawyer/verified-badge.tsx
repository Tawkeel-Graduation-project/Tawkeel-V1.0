import { BadgeCheck } from "lucide-react";
import { Badge } from "@/components/ui";

/** SCRUM-551: shown on a lawyer's card when an admin has verified them. */
export function VerifiedBadge({ className }: { className?: string }) {
  return (
    <Badge tone="success" className={className} title="راجعت إدارة المنصة بيانات هذا المحامي">
      <BadgeCheck aria-hidden className="size-3.5" />
      موثّق
    </Badge>
  );
}
