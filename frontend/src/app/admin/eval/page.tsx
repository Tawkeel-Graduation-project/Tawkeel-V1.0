import type { Metadata } from "next";
import { pageTitle } from "@/components/placeholder-page";
import { EvalRunHistory } from "@/components/admin/eval-run-history";

export const metadata: Metadata = { title: pageTitle("admin", "/admin/eval") };

export default function Page() {
  return <EvalRunHistory />;
}
