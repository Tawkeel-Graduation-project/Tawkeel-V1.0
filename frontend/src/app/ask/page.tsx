import type { Metadata } from "next";
import Link from "next/link";
import { GuestChat } from "@/components/guest/guest-chat";
import { SignedInRedirect } from "@/components/landing/signed-in-redirect";
import { Brand } from "@/components/shell/brand";
import { ButtonLink } from "@/components/ui";

export const metadata: Metadata = {
  title: "اسأل المساعد القانوني",
  description: "اسأل سؤالًا قانونيًا دون حساب، واحصل على إجابة تذكر مصدرها من القانون المصري.",
};

/**
 * SCRUM-539: the legal assistant for guests, no account needed (story
 * SCRUM-489). Public route: no RoleGuard or ConsentGate; the guest accepts
 * the guest notice instead. Signed-in users go to their own home.
 */
export default function AskPage() {
  return (
    <div className="min-h-screen bg-surface">
      <SignedInRedirect />
      <header className="border-b border-border bg-surface">
        <div className="mx-auto flex h-16 w-full max-w-6xl items-center gap-4 px-4 sm:px-6 lg:px-8">
          <Link href="/" aria-label="توكيل، الصفحة الرئيسية">
            <Brand />
          </Link>
          <div className="ms-auto flex items-center gap-2">
            <ButtonLink href="/login" variant="ghost" size="sm">
              تسجيل الدخول
            </ButtonLink>
            <ButtonLink href="/register" size="sm">
              إنشاء حساب
            </ButtonLink>
          </div>
        </div>
      </header>
      <main className="mx-auto w-full max-w-6xl px-4 py-3 sm:px-6 lg:px-8">
        <p className="mx-auto mb-3 max-w-4xl text-xs text-muted sm:text-sm">
          أنت تستخدم المساعد كزائر. لحفظ محادثاتك وطلب محامٍ،{" "}
          <Link href="/register" className="font-semibold text-primary underline-offset-2 hover:underline">
            أنشئ حسابًا
          </Link>
          .
        </p>
        <GuestChat />
      </main>
    </div>
  );
}
