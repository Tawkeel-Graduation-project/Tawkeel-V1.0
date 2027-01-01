/**
 * Keeping a guest's chat after a login or sign-up that didn't start from
 * "Request a lawyer" (#398, SCRUM-545; docs/auth.md, "Moving a guest chat into
 * an account"). The client is asked first: on a shared computer the chat may
 * be someone else's.
 *
 * Only the conversation id and, once moved, the user's id are stored
 * (sessionStorage, this tab). The chat text stays in memory.
 */
import type { ChatMessage } from "@/lib/chat/types";
import type { Role } from "@/lib/auth/types";
import { claimGuestChat, clearGuestToken, GUEST_CHAT_KEY, GuestError, readGuestToken } from "./session";

/** Outside /client: the question comes before the terms screen. */
export const KEEP_CHAT_PATH = "/ask/keep";

interface StoredChat {
  /** Null only in practice mode, which has no saved conversations. */
  conversationId: string | null;
  /** The user whose account the chat was moved to. */
  claimedBy: string | null;
}

export interface KeptChat {
  conversationId: string | null;
  /** Empty after a page reload: the text is only in memory. */
  messages: ChatMessage[];
}

let chatInMemory: KeptChat | null = null;

function store(chat: StoredChat) {
  try {
    sessionStorage.setItem(GUEST_CHAT_KEY, JSON.stringify(chat));
  } catch {
    /* storage unavailable: the user isn't asked */
  }
}

function read(): StoredChat | null {
  try {
    const value = JSON.parse(sessionStorage.getItem(GUEST_CHAT_KEY) ?? "null") as Partial<StoredChat> | null;
    if (!value || typeof value !== "object") return null;
    return {
      conversationId: typeof value.conversationId === "string" ? value.conversationId : null,
      claimedBy: typeof value.claimedBy === "string" ? value.claimedBy : null,
    };
  } catch {
    return null;
  }
}

/** The guest asked something. Ignored once their session is no longer this tab's. */
export function rememberGuestChat(guestToken: string, conversationId: string | null, messages: ChatMessage[]) {
  if (readGuestToken() !== guestToken) return;
  // Half-written and failed answers are never shown as answers later.
  chatInMemory = { conversationId, messages: messages.filter((m) => m.status === "complete") };
  store({ conversationId, claimedBy: null });
}

/** Is there a guest chat in this tab that this user can still decide about? */
export function shouldAskToKeep(user: { role: Role }): boolean {
  const chat = read();
  return user.role === "client" && chat !== null && chat.claimedBy === null && readGuestToken() !== null;
}

/** "Don't keep": nothing is sent, and this tab forgets the guest session. */
export function forgetGuestChat() {
  chatInMemory = null;
  clearGuestToken(); // also removes GUEST_CHAT_KEY
}

export type MoveFailure =
  /** The guest session ended. The user stays logged in. */
  | { status: "chat_expired" }
  /** The user's own login ended. The guest chat is kept. */
  | { status: "login_required" }
  | { status: "not_client" }
  /** Nothing is lost: the guest token is kept. */
  | { status: "retry"; network?: true; messageAr?: string };

/**
 * POST /guest/claim for this tab's guest session. The guest token is dropped
 * when the chats have moved or the session has ended, and kept otherwise.
 */
export async function moveGuestChats(userToken: string): Promise<{ status: "moved" } | MoveFailure> {
  const guestToken = readGuestToken();
  if (!guestToken) return { status: "chat_expired" };
  try {
    try {
      await claimGuestChat(guestToken, userToken);
    } catch (err) {
      // The answer may have been lost on the way: repeating is harmless.
      if (!(err instanceof GuestError && err.code === "network")) throw err;
      await claimGuestChat(guestToken, userToken);
    }
  } catch (err) {
    const { code, messageAr } = err instanceof GuestError ? err : new GuestError("unknown");
    if (code === "session_invalid") {
      clearGuestToken();
      return { status: "chat_expired" };
    }
    if (code === "login_required") return { status: "login_required" };
    if (code === "not_client") return { status: "not_client" };
    if (code === "network") return { status: "retry", network: true };
    return messageAr ? { status: "retry", messageAr } : { status: "retry" };
  }
  clearGuestToken();
  return { status: "moved" };
}

/** What to tell the user when the move can be tried again. */
export function moveRetryMessage({ messageAr, network }: { messageAr?: string; network?: true }): string {
  if (messageAr) return messageAr;
  return network
    ? "تعذّر الاتصال بالخادم. محادثتك ما زالت محفوظة؛ تحقّق من اتصالك وحاول مرة أخرى."
    : "حدث خطأ غير متوقع. محادثتك ما زالت محفوظة؛ حاول مرة أخرى.";
}

export type KeepOutcome = { status: "kept" } | MoveFailure;

let inFlight: { userId: string; outcome: Promise<KeepOutcome> } | null = null;

/** This user already chose "keep" and the move is still running. */
export function isKeepingChat(userId: string): boolean {
  return inFlight?.userId === userId;
}

/** "Keep": move the guest's chats into the signed-in account. One call at a time. */
export async function keepGuestChat(userToken: string, userId: string): Promise<KeepOutcome> {
  // Someone else's move must end first: its answer isn't about this account.
  while (inFlight && inFlight.userId !== userId) await inFlight.outcome;
  if (!inFlight) {
    const entry = {
      userId,
      outcome: keep(userToken, userId).finally(() => {
        if (inFlight === entry) inFlight = null;
      }),
    };
    inFlight = entry;
  }
  return inFlight.outcome;
}

async function keep(userToken: string, userId: string): Promise<KeepOutcome> {
  const chat = read();
  if (chat?.claimedBy === userId) return { status: "kept" };
  const conversationId = chat?.conversationId ?? null;
  const result = await moveGuestChats(userToken);
  if (result.status === "chat_expired") chatInMemory = null;
  if (result.status !== "moved") return result;
  store({ conversationId, claimedBy: userId });
  return { status: "kept" };
}

/** The chat this user just kept, for the assistant to open. Never another user's. */
export function readKeptChat(userId: string): KeptChat | null {
  const chat = read();
  if (!chat || chat.claimedBy !== userId) return null;
  const messages = chatInMemory?.conversationId === chat.conversationId ? chatInMemory.messages : [];
  return { conversationId: chat.conversationId, messages };
}

/** The assistant has opened the kept chat: the next visit starts empty as usual. */
export function clearKeptChat() {
  if (!read()?.claimedBy) return;
  chatInMemory = null;
  try {
    sessionStorage.removeItem(GUEST_CHAT_KEY);
  } catch {
    /* ignore */
  }
}
