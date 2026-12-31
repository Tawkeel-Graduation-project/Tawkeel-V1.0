"use client";

/** Signed-in visitors skip the landing page and go to their role's home, as `/` did before. */
import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { useAuth } from "@/lib/auth/auth-context";
import { clearLawyerRequest } from "@/lib/guest/lawyer-request";
import { roleHome } from "@/lib/auth/types";

export function SignedInRedirect() {
  const { user, status } = useAuth();
  const router = useRouter();

  // Back on a public page without logging in: a later, unrelated login must
  // not continue the lawyer request a guest left behind (#393).
  useEffect(() => clearLawyerRequest(), []);

  useEffect(() => {
    if (status === "authenticated" && user) router.replace(roleHome[user.role]);
  }, [status, user, router]);

  return null;
}
