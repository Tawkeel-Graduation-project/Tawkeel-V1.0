import type { Metadata } from "next";
import { KeepGuestChat } from "@/components/guest/keep-guest-chat";
import { Brand } from "@/components/shell/brand";

export const metadata: Metadata = {
  title: "الاحتفاظ بالمحادثة",
  robots: { index: false },
};

/**
 * #398 (SCRUM-545): where a client lands after logging in on a tab with a guest
 * chat. Outside /client, because the chat is moved to the account before the
 * terms screen (docs/auth.md).
 */
export default function KeepGuestChatPage() {
  return (
    <div className="min-h-screen bg-surface">
      <header className="border-b border-border bg-surface">
        <div className="mx-auto flex h-16 w-full max-w-6xl items-center px-4 sm:px-6 lg:px-8">
          <Brand />
        </div>
      </header>
      <main className="mx-auto w-full max-w-xl px-4 py-8 sm:px-6">
        <KeepGuestChat />
      </main>
    </div>
  );
}
