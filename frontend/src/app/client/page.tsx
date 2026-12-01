import type { Metadata } from "next";
import { MessagesSquare, Send, FileText, ChevronRight } from "lucide-react";
import Link from "next/link";
import { ButtonLink, Card, CardBody, CardHeader, DirectionalIcon, EmptyState, LegalDisclaimer } from "@/components/ui";
import { Hero } from "@/components/hero";

export const metadata: Metadata = { title: "الرئيسية" };

const actions = [
  {
    href: "/client/assistant",
    icon: MessagesSquare,
    title: "اسأل المساعد القانوني",
    text: "إجابات مبسّطة عن أسئلتك القانونية مع ذكر المصدر.",
  },
  {
    href: "/client/requests",
    icon: Send,
    title: "اطلب محاميًا",
    text: "نساعدك في تلخيص مشكلتك واختيار المحامي المناسب.",
  },
  {
    href: "/client/documents",
    icon: FileText,
    title: "ارفع مستندًا",
    text: "أضف العقود أو المستندات المتعلقة بمشكلتك.",
  },
];

export default function ClientHome() {
  return (
    <>
      <Hero
        eyebrow="بوابة العملاء"
        title="أهلًا بك في توكيل"
        description="ابدأ بسؤال قانوني، أو اطلب محاميًا مناسبًا لمشكلتك. نحن نرتّب المعلومات، وأنت تقرّر."
        actions={
          <>
            <ButtonLink href="/client/assistant" icon={<MessagesSquare aria-hidden className="size-4" />}>
              اسأل سؤالًا
            </ButtonLink>
            <ButtonLink href="/client/requests" variant="secondary">
              اطلب محاميًا
            </ButtonLink>
          </>
        }
      />

      <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
        {actions.map(({ href, icon: Icon, title, text }) => (
          <Link key={href} href={href} className="group">
            <Card className="h-full p-5 transition-colors group-hover:border-primary/40">
              <div className="flex items-start gap-3">
                <div className="min-w-0 flex-1">
                  <h2 className="flex items-center gap-2 font-semibold">
                    <Icon aria-hidden className="size-4 shrink-0 text-primary" />
                    {title}
                  </h2>
                  <p className="mt-1 text-sm text-muted">{text}</p>
                </div>
                <DirectionalIcon className="mt-1 text-muted transition-transform group-hover:-translate-x-0.5 group-hover:text-primary">
                  <ChevronRight aria-hidden className="size-4" />
                </DirectionalIcon>
              </div>
            </Card>
          </Link>
        ))}
      </div>

      <LegalDisclaimer className="mt-6" />

      <Card className="mt-6">
        <CardHeader title="طلباتك الأخيرة" description="حالة الطلبات التي أرسلتها إلى المحامين" />
        <CardBody className="p-0">
          <EmptyState
            title="لا توجد طلبات بعد"
            description="عندما ترسل طلبًا إلى محامٍ سيظهر هنا مع حالته."
            action={<ButtonLink href="/client/requests">اطلب محاميًا</ButtonLink>}
          />
        </CardBody>
      </Card>
    </>
  );
}
