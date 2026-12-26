import type { Metadata } from "next";
import { pageTitle } from "@/components/placeholder-page";
import { VerificationQueue } from "@/components/admin/verification-queue";

export const metadata: Metadata = { title: pageTitle("admin", "/admin/verification") };

export default function Page() {
  return <VerificationQueue />;
}
