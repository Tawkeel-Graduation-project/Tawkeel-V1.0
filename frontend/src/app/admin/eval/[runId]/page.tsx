"use client";

import { useParams } from "next/navigation";
import { EvalRunResults } from "@/components/admin/eval-run-results";

export default function EvalRunPage() {
  const { runId } = useParams<{ runId: string }>();
  return <EvalRunResults id={runId} />;
}
