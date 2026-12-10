import type { Metadata } from "next";
import { pageTitle } from "@/components/placeholder-page";
import { LawyerProfileEditor } from "@/components/lawyer/profile-editor";

export const metadata: Metadata = { title: pageTitle("lawyer", "/lawyer/profile") };

export default function Page() {
  return <LawyerProfileEditor />;
}
