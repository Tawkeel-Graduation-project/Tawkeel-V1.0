import { Scale, HelpCircle } from "lucide-react";
import { SUGGESTED_QUESTIONS, type SuggestedQuestion } from "@/lib/chat/types";
import { Badge } from "@/components/ui";

interface ChatEmptyStateProps {
  onSelectQuestion: (question: string) => void;
  /** No free questions left: the examples can't be asked (SCRUM-543). */
  disabled?: boolean;
}

export function ChatEmptyState({ onSelectQuestion, disabled = false }: ChatEmptyStateProps) {
  return (
    <div className="flex flex-col items-center justify-center py-6 text-center sm:py-10">
      <Scale aria-hidden className="mb-4 size-8 text-primary" />
      <p className="mb-2 text-xs font-medium text-muted">مساعد قانوني معتمد بالتشريعات المصرية</p>

      <h2 className="text-xl font-bold tracking-tight text-foreground sm:text-2xl">
        كيف يمكنني مساعدتك قانونياً اليوم؟
      </h2>
      <p className="mt-2 max-w-lg text-sm leading-relaxed text-muted">
        اطرح أي استفسار حول حقوقك والتزاماتك في القانون المصري، وسأستخرج لك المواد والنصوص القانونية المؤيدة للإجابة فوراً.
      </p>

      {/* Suggested prompts list */}
      <div className="mt-8 w-full max-w-2xl">
        <div className="mb-3 flex items-center justify-between px-1 text-xs font-medium text-muted">
          <span className="inline-flex items-center gap-1.5">
            <HelpCircle aria-hidden className="size-3.5 text-vivid" />
            نماذج أسئلة شائعة يمكنك البدء بها:
          </span>
          <span>انقر لطرح السؤال</span>
        </div>

        <div className="grid gap-2.5 sm:grid-cols-2">
          {SUGGESTED_QUESTIONS.map((item: SuggestedQuestion) => (
            <button
              key={item.id}
              type="button"
              disabled={disabled}
              onClick={() => onSelectQuestion(item.question)}
              className="group disabled:pointer-events-none disabled:opacity-50 flex flex-col items-start gap-1.5 rounded-xl border border-border bg-surface p-3.5 text-start transition-all hover:border-primary/40 hover:bg-surface-muted"
            >
              <div className="flex w-full items-center justify-between">
                <Badge tone="neutral" className="text-[11px]">
                  {item.category}
                </Badge>
                <span className="text-xs font-semibold text-primary opacity-0 transition-opacity group-hover:opacity-100">
                  اسأل الآن ←
                </span>
              </div>
              <p className="text-xs leading-relaxed font-medium text-foreground group-hover:text-primary">
                {item.question}
              </p>
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}
