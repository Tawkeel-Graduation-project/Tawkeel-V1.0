"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { BookOpenCheck, FileCheck2, Scale } from "lucide-react";
import { LoadingState } from "@/components/ui";
import { Brand } from "@/components/shell/brand";
import { useAuth } from "@/lib/auth/auth-context";
import { pathAfterSignIn } from "@/lib/guest/lawyer-request";

/** What Tawkeel does, said once on the brand panel. Kept to claims the product makes good on. */
const points = [
  { icon: BookOpenCheck, text: "إجابات تذكر المادة القانونية ومصدرها" },
  { icon: FileCheck2, text: "لا يصل ملخص مشكلتك إلى محامٍ إلا بعد موافقتك" },
  { icon: Scale, text: "محامون يراجعون الملخص ويقرّرون قبول الطلب" },
];

/**
 * Frame shared by the login and register screens: the form on plain white on
 * the start side, and a solid teal brand panel on the end side that says what
 * Tawkeel is. The panel is hidden on small screens, where the logo sits above
 * the form instead. Signed-in users are sent straight to their role's home (or
 * to the lawyer request they started as a guest, #393), unless `allowSignedIn`
 * is set (the emailed-link pages: a signed-in user who opens a verify or reset
 * link must still reach the page).
 */
export function AuthLayout({
  title,
  description,
  children,
  footer,
  allowSignedIn = false,
}: {
  title: string;
  description?: string;
  children: React.ReactNode;
  footer?: React.ReactNode;
  allowSignedIn?: boolean;
}) {
  const { user, status } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (!allowSignedIn && status === "authenticated" && user) router.replace(pathAfterSignIn(user));
  }, [allowSignedIn, status, user, router]);

  if (status === "loading" || (status === "authenticated" && !allowSignedIn)) {
    return (
      <main className="grid min-h-screen place-items-center">
        <LoadingState label={status === "loading" ? undefined : "جارٍ التحويل…"} />
      </main>
    );
  }

  return (
    <main className="grid min-h-screen bg-surface lg:grid-cols-[1fr_minmax(0,34rem)]">
      {/* Form (start side: right in RTL) */}
      <div className="flex flex-col px-6 py-10 sm:px-12">
        <Brand className="lg:hidden" />
        <div className="my-auto w-full max-w-md self-center py-10">
          <h1 className="text-2xl font-bold">{title}</h1>
          {description ? <p className="mt-2 text-muted">{description}</p> : null}
          <div className="mt-8">{children}</div>
          {footer ? <div className="mt-8 text-sm text-muted">{footer}</div> : null}
        </div>
      </div>

      {/* Brand panel (end side: left in RTL) */}
      <aside className="hidden flex-col justify-between bg-primary p-12 text-primary-foreground lg:flex">
        <Brand inverse subtitle="مساعدك القانوني الذكي" />

        <div>
          <p className="text-3xl leading-snug font-bold">
            افهم موقفك القانوني،
            <br />
            ثم اختر المحامي المناسب.
          </p>
          <p className="mt-4 max-w-md text-primary-foreground/80">
            اسأل عن حقوقك في القانون المصري واحصل على إجابة مدعومة بالنصوص، وحين تحتاج محاميًا نرتّب قضيتك في
            ملخص واضح.
          </p>
          <ul className="mt-10 space-y-4">
            {points.map(({ icon: Icon, text }) => (
              <li key={text} className="flex items-start gap-3">
                <Icon aria-hidden className="mt-1 size-5 shrink-0 text-primary-foreground/80" />
                <span>{text}</span>
              </li>
            ))}
          </ul>
        </div>

        <p className="text-xs text-primary-foreground/70">
          المعلومات للاسترشاد فقط، ولا تُغني عن استشارة محامٍ مختص.
        </p>
      </aside>
    </main>
  );
}
