import { Scale } from "lucide-react";
import { cn } from "@/lib/cn";

export function Brand({
  subtitle,
  inverse = false,
  className,
}: {
  subtitle?: string;
  /** Use on a solid teal field (the login panel): the mark and text flip to light. */
  inverse?: boolean;
  className?: string;
}) {
  return (
    <div className={cn("flex items-center gap-2.5", className)}>
      <span
        className={cn(
          "flex size-9 items-center justify-center rounded-lg",
          inverse ? "bg-primary-foreground text-primary" : "bg-primary text-primary-foreground",
        )}
      >
        <Scale aria-hidden className="size-5" />
      </span>
      <span className="leading-tight">
        <span className="block text-lg font-bold">توكيل</span>
        {subtitle ? (
          <span className={cn("block text-xs", inverse ? "text-primary-foreground/75" : "text-muted")}>{subtitle}</span>
        ) : null}
      </span>
    </div>
  );
}
