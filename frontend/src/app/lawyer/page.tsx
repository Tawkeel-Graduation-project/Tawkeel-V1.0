import type { Metadata } from "next";
import Link from "next/link";
import { Inbox, Search } from "lucide-react";
import { Hero, heroButton, heroGhostButton } from "@/components/hero";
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
            <Link href="/lawyer/requests" className={heroButton}>
              <Inbox aria-hidden className="size-4" />
              فتح صندوق الطلبات
            </Link>
            <Link href="/lawyer/research" className={heroGhostButton}>
              <Search aria-hidden className="size-4" />
              بحث قانوني
            </Link>
          </>
        }
      />

      <LawyerDashboardOverview />
    </>
  );
}
