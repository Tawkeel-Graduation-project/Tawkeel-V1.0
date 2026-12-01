import type { Metadata } from "next";
import { Inbox, Search } from "lucide-react";
import { Hero } from "@/components/hero";
import { ButtonLink } from "@/components/ui";
import { LawyerDashboardOverview } from "@/components/lawyer/dashboard-overview";

export const metadata: Metadata = { title: "لوحة التحكم" };

export default function LawyerDashboard() {
  return (
    <>
      <Hero
        eyebrow="مساحة عمل المحامي"
        title="لوحة التحكم"
        description="نظرة سريعة على طلباتك وقضاياك. كل ما يقترحه الذكاء الاصطناعي يبقى مسودة حتى توافق عليه."
        actions={
          <>
            <ButtonLink href="/lawyer/requests" icon={<Inbox aria-hidden className="size-4" />}>
              فتح صندوق الطلبات
            </ButtonLink>
            <ButtonLink href="/lawyer/research" variant="secondary" icon={<Search aria-hidden className="size-4" />}>
              بحث قانوني
            </ButtonLink>
          </>
        }
      />

      <LawyerDashboardOverview />
    </>
  );
}
