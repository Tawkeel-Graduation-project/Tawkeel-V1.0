"use client";

import { useAuth } from "@/lib/auth/auth-context";
import { ChatScreen } from "./chat-screen";

/**
 * The signed-in client's chat. It starts again when another account signs in
 * from another tab, so one account's messages and balance never stay on screen
 * for the next. Keyed by the user, not the token: a new token for the same
 * user keeps the chat.
 */
export function ClientChat() {
  const { user } = useAuth();
  return <ChatScreen key={user?.id} />;
}
