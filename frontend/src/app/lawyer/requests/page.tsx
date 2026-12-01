import type { Metadata } from "next";
import { pageTitle } from "@/components/placeholder-page";
import { LawyerRequestsInbox } from "@/components/lawyer/requests-inbox";

export const metadata: Metadata = { title: pageTitle("lawyer", "/lawyer/requests") };

export default function Page() {
  return <LawyerRequestsInbox />;
}
