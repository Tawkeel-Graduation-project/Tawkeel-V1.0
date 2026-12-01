"use client";

import { useParams } from "next/navigation";
import { LawyerCaseDetail } from "@/components/lawyer/case-detail";

export default function LawyerCasePage() {
  const { id } = useParams<{ id: string }>();
  return <LawyerCaseDetail id={id} />;
}
