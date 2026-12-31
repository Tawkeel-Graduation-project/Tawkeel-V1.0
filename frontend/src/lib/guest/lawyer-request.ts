/**
 * "Request a lawyer" for guests (#393, SCRUM-540; docs/auth.md, "Moving a
 * guest chat into an account").
 *
 * The gate saves which conversation the guest wants a lawyer for, the guest
 * logs in or signs up, and /ask/continue then moves the chat to the account
 * (POST /guest/claim, SCRUM-544) and starts the request from it.
 *
 * Only the conversation id is stored (sessionStorage, this tab). It is not in
 * the URL, and the chat text is never written to storage.
 */
import type { ChatMessage } from "@/lib/chat/types";
import { roleHome, type Role } from "@/lib/auth/types";
import { KEEP_CHAT_PATH, moveGuestChats, shouldAskToKeep, type MoveFailure } from "./keep-chat";

export const LAWYER_REQUEST_KEY = "tawkeel.lawyerRequest";
/** Outside /client: the claim comes before the terms screen. */
export const LAWYER_REQUEST_PATH = "/ask/continue";

export interface PendingLawyerRequest {
  /** Null only in practice mode, which has no saved conversations. */
  conversationId: string | null;
  /** The user whose account the chat is already in: they don't claim again after a reload. */
  claimedBy: string | null;
}

/** In memory only. Practice mode needs them; the backend has its own copy. */
let messages: ChatMessage[] = [];

function store(pending: PendingLawyerRequest) {
  try {
    sessionStorage.setItem(LAWYER_REQUEST_KEY, JSON.stringify(pending));
  } catch {
    /* storage unavailable: the user lands on their home after login */
  }
}

export function saveLawyerRequest(conversationId: string | null, chat: ChatMessage[]) {
  messages = chat;
  store({ conversationId, claimedBy: null });
}

export function readLawyerRequest(): PendingLawyerRequest | null {
  try {
    const value = JSON.parse(sessionStorage.getItem(LAWYER_REQUEST_KEY) ?? "null") as Partial<PendingLawyerRequest> | null;
    if (!value || typeof value !== "object") return null;
    return {
      conversationId: typeof value.conversationId === "string" ? value.conversationId : null,
      claimedBy: typeof value.claimedBy === "string" ? value.claimedBy : null,
    };
  } catch {
    return null;
  }
}

export function requestMessages(): ChatMessage[] {
  return messages;
}

export function clearLawyerRequest() {
  messages = [];
  try {
    sessionStorage.removeItem(LAWYER_REQUEST_KEY);
  } catch {
    /* ignore */
  }
}

interface SignedInUser {
  id: string;
  role: Role;
}

/** Can this user continue the pending request? Not one already in someone else's account. */
export function canContinueRequest(user: SignedInUser): boolean {
  const pending = readLawyerRequest();
  return user.role === "client" && pending !== null && (pending.claimedBy ?? user.id) === user.id;
}

/**
 * Where a user goes after login or sign-up. Only a client continues a request;
 * a client with another guest chat in this tab is asked whether to keep it (#398).
 * Anyone else ends it, so the next client to log in on this tab doesn't get a
 * chat that isn't theirs. The guest session itself is left alone.
 */
export function pathAfterSignIn(user: SignedInUser): string {
  if (canContinueRequest(user)) return LAWYER_REQUEST_PATH;
  clearLawyerRequest();
  return shouldAskToKeep(user) ? KEEP_CHAT_PATH : roleHome[user.role];
}

export type ClaimOutcome = { status: "claimed"; conversationId: string | null } | MoveFailure;

let inFlight: Promise<ClaimOutcome> | null = null;

/** Move the guest's chats into the signed-in account. One call at a time. */
export function claimForLawyerRequest(userToken: string, userId: string): Promise<ClaimOutcome> {
  inFlight ??= claim(userToken, userId).finally(() => {
    inFlight = null;
  });
  return inFlight;
}

async function claim(userToken: string, userId: string): Promise<ClaimOutcome> {
  const pending = readLawyerRequest();
  const conversationId = pending?.conversationId ?? null;
  if (pending?.claimedBy === userId) return { status: "claimed", conversationId };

  const result = await moveGuestChats(userToken);
  if (result.status === "chat_expired") clearLawyerRequest();
  if (result.status !== "moved") return result;
  store({ conversationId, claimedBy: userId });
  return { status: "claimed", conversationId };
}
