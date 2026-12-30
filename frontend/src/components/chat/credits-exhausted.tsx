import { Alert, Button, ButtonLink } from "@/components/ui";
import { renewalDate } from "@/lib/chat/credits";

/**
 * Shown above the message box when no free questions are left (SCRUM-543):
 * guests are asked to log in, accounts are told when their questions renew.
 */
export function CreditsExhausted({
  isGuest,
  resetsAt,
  onRecheck,
}: {
  isGuest: boolean;
  resetsAt: string | null;
  /** Opens the message box again: a question may have been given back since. */
  onRecheck: () => void;
}) {
  const recheck = (
    <Button size="sm" variant="ghost" onClick={onRecheck}>
      إعادة المحاولة
    </Button>
  );
  if (isGuest) {
    return (
      <Alert tone="warning" title="انتهت أسئلتك المجانية كزائر">
        <p>سجّل الدخول أو أنشئ حسابًا لتحصل على أسئلة مجانية كل شهر.</p>
        <div className="mt-3 flex flex-wrap gap-2">
          <ButtonLink href="/login" size="sm">
            تسجيل الدخول
          </ButtonLink>
          <ButtonLink href="/register" size="sm" variant="secondary">
            إنشاء حساب
          </ButtonLink>
          {recheck}
        </div>
      </Alert>
    );
  }
  return (
    <Alert tone="warning" title="انتهت أسئلتك المجانية لهذا الشهر" className="mb-3">
      <p>
        {resetsAt ? `تتجدد أسئلتك المجانية في ${renewalDate(resetsAt)}.` : "تتجدد أسئلتك المجانية في بداية الشهر القادم."}
      </p>
      <div className="mt-2">{recheck}</div>
    </Alert>
  );
}
