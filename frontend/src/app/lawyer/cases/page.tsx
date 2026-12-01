import type { Metadata } from "next";
import { pageTitle } from "@/components/placeholder-page";
import { LawyerCasesList } from "@/components/lawyer/cases-list";

export const metadata: Metadata = { title: pageTitle("lawyer", "/lawyer/cases") };

export default function Page() {
  return <LawyerCasesList />;
}
