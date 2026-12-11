import type { Metadata } from "next";
import { pageTitle } from "@/components/placeholder-page";
import { LawyerAvailabilityEditor } from "@/components/lawyer/availability-editor";

export const metadata: Metadata = { title: pageTitle("lawyer", "/lawyer/schedule") };

export default function Page() {
  return <LawyerAvailabilityEditor />;
}
