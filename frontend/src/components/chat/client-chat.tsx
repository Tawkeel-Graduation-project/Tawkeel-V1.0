"use client";

import { useEffect, useState } from "react";
import { useAuth } from "@/lib/auth/auth-context";
import { clearKeptChat, readKeptChat } from "@/lib/guest/keep-chat";
import { ChatScreen } from "./chat-screen";

/**
 * The signed-in client's chat. It starts again when another account signs in
 * from another tab, so one account's messages and balance never stay on screen
 * for the next. Keyed by the user, not the token: a new token for the same
 * user keeps the chat.
 */
export function ClientChat() {
  const { user } = useAuth();
  return user ? <AccountChat key={user.id} userId={user.id} /> : null;
}

/** Opens with the guest chat this user just kept, if any (#398), once. */
function AccountChat({ userId }: { userId: string }) {
  const [keptChat] = useState(() => readKeptChat(userId));
  useEffect(() => clearKeptChat(), []);
  return <ChatScreen keptChat={keptChat} />;
}
