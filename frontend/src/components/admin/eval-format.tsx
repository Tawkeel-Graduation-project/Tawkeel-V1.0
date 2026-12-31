import { Badge } from "@/components/ui";
import { formatNumber } from "@/lib/format";

/** 0..1 as a percentage, e.g. "92.6%". */
export function percent(value: number) {
  return formatNumber(value, { style: "percent", maximumFractionDigits: 1 });
}

/** Score change between two runs, in percentage points. */
export function ScoreChange({ change }: { change: number | null }) {
  if (change === null) return <Badge tone="neutral">أول تشغيل لهذا النموذج</Badge>;
  const points = Math.round(change * 1000) / 10;
  if (points === 0) return <Badge tone="neutral">دون تغيير</Badge>;
  return (
    <Badge tone={points > 0 ? "success" : "danger"}>
      {formatNumber(points, { signDisplay: "always", maximumFractionDigits: 1 })} نقطة
    </Badge>
  );
}
