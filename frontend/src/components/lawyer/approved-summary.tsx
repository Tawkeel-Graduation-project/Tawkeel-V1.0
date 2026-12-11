import { BookOpen, FileText } from "lucide-react";
import { Card, CardBody, CardHeader, Badge } from "@/components/ui";
import { ALL_FIELDS, FIELD_LABELS, displayValue, type IntakeFieldKey } from "@/lib/intake/fields";
import type { CitedArticle } from "@/lib/intake/api";
import { summaryValue, type ApprovedSummary } from "@/lib/lawyer/api";
import { slotText, sortSlots } from "@/lib/availability/slots";
import { formatRequestDate } from "@/components/requests/request-status-badge";
import { cn } from "@/lib/cn";

const NOT_PROVIDED = "غير مذكور";
/** Shown full width: they tend to be long. */
const LONG_FIELDS: IntakeFieldKey[] = ["facts", "parties", "key_dates", "documents", "deadlines"];

/**
 * The summary exactly as the client approved it (SCRUM-357; reused by the
 * case page). Overview first, then the 10 fields and the weekly times the
 * client picked (SCRUM-379), then the articles the assistant cited in the
 * client's chat, labelled as reference only.
 */
export function ApprovedSummaryView({ summary }: { summary: ApprovedSummary | null }) {
  if (!summary) {
    return (
      <Card>
        <CardBody>
          <p className="text-sm text-muted">لا يتوفر ملخص لهذا الطلب.</p>
        </CardBody>
      </Card>
    );
  }
  return (
    <div className="space-y-4">
      <Card>
        <CardHeader
          title={
            <span className="inline-flex items-center gap-2">
              <FileText aria-hidden className="size-4 text-vivid" />
              ملخص الطلب
            </span>
          }
          description={
            summary.approvedAt
              ? `كما راجعه العميل ووافق عليه في ${formatRequestDate(summary.approvedAt)}.`
              : "كما راجعه العميل ووافق عليه."
          }
        />
        <CardBody className="space-y-4">
          {/* No overview (e.g. the model could not write one): show nothing
              rather than an empty "not provided" box at the top. */}
          {summary.overview ? (
            <div data-field="overview" className="rounded-xl border border-border bg-surface-muted/40 p-3">
              <p className="text-xs font-semibold text-muted">نبذة</p>
              <p className="mt-1 whitespace-pre-wrap break-words text-sm leading-relaxed text-foreground" dir="auto">
                {summary.overview}
              </p>
            </div>
          ) : null}

          <dl className="grid gap-x-6 gap-y-3 sm:grid-cols-2">
            {ALL_FIELDS.map((f) => {
              const value = summaryValue(summary, f);
              return (
                <div key={f} data-field={f} className={cn("min-w-0", LONG_FIELDS.includes(f) && "sm:col-span-2")}>
                  <dt className="text-xs font-semibold text-muted">{FIELD_LABELS[f]}</dt>
                  <dd
                    className={cn(
                      "mt-0.5 whitespace-pre-wrap break-words text-sm leading-relaxed",
                      value === null ? "italic text-muted" : "text-foreground",
                    )}
                    dir="auto"
                  >
                    {value === null ? NOT_PROVIDED : displayValue(f, value)}
                  </dd>
                </div>
              );
            })}
            {summary.preferredTimes.length > 0 ? (
              <div data-field="preferred_times_structured" className="min-w-0 sm:col-span-2">
                <dt className="text-xs font-semibold text-muted">الأوقات المناسبة للعميل كل أسبوع (بتوقيت القاهرة)</dt>
                <dd className="mt-1">
                  <ul className="flex flex-wrap gap-1.5">
                    {sortSlots(summary.preferredTimes).map((s) => (
                      <li key={`${s.weekday}-${s.start}`}>
                        <Badge tone="neutral">{slotText(s)}</Badge>
                      </li>
                    ))}
                  </ul>
                </dd>
              </div>
            ) : null}
          </dl>
        </CardBody>
      </Card>

      {summary.citedArticles.length > 0 ? <CitedArticles articles={summary.citedArticles} /> : null}
    </div>
  );
}

function articleLabel(a: CitedArticle): string | null {
  if (!a.articleNumber) return a.title;
  return /^ال?مادة/.test(a.articleNumber) ? a.articleNumber : `المادة ${a.articleNumber}`;
}

function CitedArticles({ articles }: { articles: CitedArticle[] }) {
  return (
    <Card>
      <CardHeader
        title={
          <span className="inline-flex items-center gap-2">
            <BookOpen aria-hidden className="size-4 text-vivid" />
            مواد أشار إليها المساعد للعميل
          </span>
        }
        description="نُقلت كما وردت في محادثة العميل مع المساعد القانوني، للاطلاع فقط. لم يراجعها محامٍ."
      />
      <CardBody>
        <ul className="flex flex-wrap gap-1.5">
          {articles.map((a, i) => (
            <li key={i}>
              <Badge tone="neutral">{[a.sourceName, articleLabel(a)].filter(Boolean).join(" – ")}</Badge>
            </li>
          ))}
        </ul>
      </CardBody>
    </Card>
  );
}
