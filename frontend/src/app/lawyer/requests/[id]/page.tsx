"use client";

import { useParams } from "next/navigation";
import { LawyerRequestDetail } from "@/components/lawyer/request-detail";

export default function LawyerRequestPage() {
  const { id } = useParams<{ id: string }>();
  return <LawyerRequestDetail id={id} />;
}
