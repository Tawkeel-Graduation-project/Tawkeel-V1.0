import type { Metadata } from "next";
import { pageTitle } from "@/components/placeholder-page";
import { LawyerVerificationUploads } from "@/components/lawyer/verification-uploads";

export const metadata: Metadata = { title: pageTitle("lawyer", "/lawyer/verification") };

export default function Page() {
  return <LawyerVerificationUploads />;
}
