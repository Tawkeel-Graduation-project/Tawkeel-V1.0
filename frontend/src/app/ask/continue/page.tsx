import type { Metadata } from "next";
import { ContinueLawyerRequest } from "@/components/guest/continue-lawyer-request";
import { Brand } from "@/components/shell/brand";

export const metadata: Metadata = {
  title: "طلب محامٍ",
  robots: { index: false },
};

/**
 * #393 (SCRUM-540): where a guest lands after logging in from "Request a
 * lawyer". Outside /client, because the chat is moved to the account before
 * the terms screen (docs/auth.md).
 */
export default function ContinueLawyerRequestPage() {
  return (
    <div className="min-h-screen bg-surface">
      <header className="border-b border-border bg-surface">
        <div className="mx-auto flex h-16 w-full max-w-6xl items-center px-4 sm:px-6 lg:px-8">
          <Brand />
        </div>
      </header>
      <main className="mx-auto w-full max-w-3xl px-4 py-8 sm:px-6">
        <h1 className="sr-only">طلب محامٍ</h1>
        <ContinueLawyerRequest />
      </main>
    </div>
  );
}
