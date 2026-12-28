/**
 * Legal assistant chat API (SCRUM-462, backend SCRUM-461).
 *
 * With NEXT_PUBLIC_API_URL set, questions go to the FastAPI backend:
 *
 *   POST {API}/client/chat         { question, conversation_id? }
 *     200 -> { conversation_id, reply }   reply = services/rag/presenter.py AssistantReply
 *   POST {API}/client/chat/stream  same body; newline-delimited JSON events:
 *     {"type":"started","conversation_id"} -> {"type":"claim","claim":{...}} per
 *     sentence as soon as it is written and checked -> {"type":"reply","reply":{...}}
 *     (the final answer with its citations, replacing the sentences)
 *
 * The backend saves the question and the reply in the client's conversation,
 * so "Request a Lawyer" can start from that saved chat. Without a backend the
 * chat keeps the placeholder answers in mock-stream.ts (practice mode).
 *
 * Guests (SCRUM-539) use the same calls with audience "guest":
 * POST {API}/guest/chat and /guest/chat/stream, with the guest token
 * (lib/guest/session.ts). A guest 401 is `guest_session_invalid` and a 403
 * `notice_required` means the guest notice must be accepted (again).
 */

import type { ChatClaim, ChatErrorType, ChatMessage, ChatNotice, ChatReplyKind, Citation } from "./types";
import { errorCode, noticeConsentRequired } from "@/lib/legal/api";
import {
  CONSENT_REQUIRED_MESSAGE_AR,
  CONSENT_REQUIRED_TITLE_AR,
  RATE_LIMIT_MESSAGE_AR,
  chatServiceDisplay,
} from "@/lib/errors";

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

/** True when answers come from the real legal assistant. */
export const chatUsesBackend = Boolean(API_URL);

/** Who is asking: a signed-in client (`/client`) or a guest (`/guest`). */
export type ChatAudience = "client" | "guest";

/** Shown on the failed answer when the guest notice must be accepted first. */
export const GUEST_NOTICE_REQUIRED_AR = "يرجى قراءة إشعار الاستخدام والموافقة عليه، ثم أعد إرسال سؤالك.";
/** Shown on the failed answer when the guest session ended. */
export const GUEST_SESSION_ENDED_AR = "انتهت جلسة الزائر. بدأنا جلسة جديدة، أعد إرسال سؤالك.";

interface ReplyResponse {
  kind: ChatReplyKind;
  claims: { text: string; source_ids: string[]; supported: boolean }[];
  citations: {
    label: string;
    source_type: "law" | "ruling" | string;
    source_name: string;
    article_number: string | null;
    url: string | null;
    excerpt: string;
  }[];
  has_unsupported_claims: boolean;
  clarification_question: string | null;
  notice: { kind: ChatReplyKind; message_ar: string; retryable: boolean; show_lawyer_cta: boolean } | null;
}

interface ChatResponse {
  conversation_id: string;
  reply: ReplyResponse;
}

/** The fields of the assistant message that come from one reply. */
export type AssistantFields = Pick<
  ChatMessage,
  | "content"
  | "citations"
  | "claims"
  | "status"
  | "hasNoSource"
  | "hasUnsupportedClaims"
  | "clarificationQuestion"
  | "notice"
  | "errorType"
  | "errorMessage"
>;

const ERROR_KINDS: ChatReplyKind[] = ["invalid_question", "temporarily_unavailable", "answer_failed"];

function articleLabel(number: string | null): string | undefined {
  if (!number) return undefined;
  return /^ال?مادة/.test(number) ? number : `المادة ${number}`;
}

export function toAssistantFields(reply: ReplyResponse): AssistantFields {
  const notice: ChatNotice | undefined = reply.notice
    ? {
        kind: reply.notice.kind,
        message: reply.notice.message_ar,
        retryable: reply.notice.retryable,
        showLawyerCta: reply.notice.show_lawyer_cta,
      }
    : undefined;
  const claims: ChatClaim[] = reply.claims.map((c) => ({
    text: c.text,
    sourceIds: c.source_ids,
    supported: c.supported,
  }));
  const citations: Citation[] = reply.citations.map((c) => ({
    id: c.label,
    sourceType: c.source_type === "ruling" ? "حكم قضائي" : "تشريع مصري",
    sourceName: c.source_name,
    articleNumber: articleLabel(c.article_number),
    text: c.excerpt,
    url: c.url ?? undefined,
  }));
  const failed = ERROR_KINDS.includes(reply.kind);
  return {
    content: claims.map((c) => c.text).join("\n") || reply.clarification_question || "",
    claims,
    citations,
    status: failed ? "error" : "complete",
    hasNoSource: reply.kind === "no_source",
    hasUnsupportedClaims: reply.has_unsupported_claims,
    clarificationQuestion: reply.clarification_question ?? undefined,
    notice,
    errorType: failed ? (reply.kind as ChatErrorType) : undefined,
    errorMessage: failed ? notice?.message : undefined,
  };
}

export type ChatApiErrorKind =
  | "network"
  | "unauthorized"
  | "consent_required"
  | "general"
  | "service"
  // Guests only (SCRUM-539): the session ended / the notice is not accepted.
  | "guest_session_invalid"
  | "notice_required";

/**
 * Thrown when no answer came back. `message` is the kind: "network",
 * "unauthorized", "consent_required" (403: the terms and privacy notice must
 * be accepted first, SCRUM-615), "general", or "service" for a failure the
 * backend explained in Arabic (SCRUM-527): the stream's last `error` event,
 * or a 503 `budget_exceeded` / 429 `user_limit_reached` body. Then
 * `messageAr` is shown as is, `retryable` decides whether "retry" is offered
 * and `code` picks the title.
 */
export class ChatApiError extends Error {
  constructor(
    kind: ChatApiErrorKind,
    public messageAr?: string,
    public retryable?: boolean,
    public code?: string,
  ) {
    super(kind);
  }
}

/** The error fields of the assistant message when no answer came back. */
export type FailedFields = Required<Pick<ChatMessage, "errorType" | "errorMessage">> &
  Pick<ChatMessage, "errorTitle" | "notice">;

/**
 * What the chat shows for anything `askLegalAssistantStream` threw
 * (SCRUM-527, SCRUM-615): the backend's Arabic message as is, with the title
 * and actions its `code` calls for; fixed Arabic text otherwise.
 */
export function failedFields(err: unknown): FailedFields {
  const kind = err instanceof ChatApiError ? err.message : "general";
  if (err instanceof ChatApiError && kind === "service" && err.messageAr) {
    const display = chatServiceDisplay(err.code, err.retryable);
    return {
      errorType: "temporarily_unavailable",
      errorMessage: err.messageAr,
      errorTitle: display.title,
      notice: {
        kind: "temporarily_unavailable",
        message: err.messageAr,
        retryable: display.retryable,
        showLawyerCta: display.showLawyerCta,
      },
    };
  }
  if (kind === "consent_required") {
    // No retry on this card: it can only fail again until the consent gate
    // (opened by failure()) is accepted. The message asks to resend after that.
    return {
      errorType: "general",
      errorMessage: CONSENT_REQUIRED_MESSAGE_AR,
      errorTitle: CONSENT_REQUIRED_TITLE_AR,
      notice: { kind: "temporarily_unavailable", message: CONSENT_REQUIRED_MESSAGE_AR, retryable: false, showLawyerCta: false },
    };
  }
  if (kind === "notice_required") {
    return { errorType: "general", errorMessage: GUEST_NOTICE_REQUIRED_AR };
  }
  if (kind === "guest_session_invalid") {
    return { errorType: "general", errorMessage: GUEST_SESSION_ENDED_AR };
  }
  if (kind === "network") {
    return { errorType: "network", errorMessage: "تعذّر الاتصال بالمساعد القانوني. تحقّق من اتصالك ثم أعد المحاولة." };
  }
  if (kind === "unauthorized") {
    return { errorType: "general", errorMessage: "انتهت جلستك. يرجى تسجيل الدخول مرة أخرى." };
  }
  return { errorType: "general", errorMessage: "حدث خطأ غير متوقع أثناء معالجة السؤال القانوني." };
}

/**
 * Whether the chat's general error bar shows `errorText`. Not when it is the
 * failed answer's own message, which that answer's card already shows
 * (SCRUM-615); yes for anything else, such as the offline message sent after
 * a failed answer.
 */
export function showsErrorBar(errorText: string | null, lastMessage: ChatMessage | undefined): boolean {
  if (!errorText) return false;
  return !(lastMessage?.status === "error" && lastMessage.errorMessage === errorText);
}

interface ServiceError {
  code?: unknown;
  message_ar?: unknown;
  retryable?: unknown;
}

/** A backend-explained failure, or null if `data` isn't one. Exported for tests. */
export function serviceError(data: ServiceError | null | undefined): ChatApiError | null {
  if (!data || typeof data.message_ar !== "string" || !data.message_ar.trim()) return null;
  return new ChatApiError(
    "service",
    data.message_ar,
    typeof data.retryable === "boolean" ? data.retryable : undefined,
    typeof data.code === "string" ? data.code : undefined,
  );
}

/**
 * The error for a failed response: the backend's Arabic message when it sent
 * one. A 403 consent_required also opens <ConsentGate>. Exported for tests.
 */
export async function failure(res: Response): Promise<ChatApiError> {
  if (await noticeConsentRequired(res)) {
    return new ChatApiError("consent_required", CONSENT_REQUIRED_MESSAGE_AR, true, "consent_required");
  }
  if (res.status === 401) {
    return (await errorCode(res)) === "guest_session_invalid"
      ? new ChatApiError("guest_session_invalid")
      : new ChatApiError("unauthorized");
  }
  if (res.status === 403 && (await errorCode(res)) === "notice_required") {
    return new ChatApiError("notice_required");
  }
  let explained: ChatApiError | null = null;
  try {
    const body = (await res.clone().json()) as { detail?: ServiceError };
    explained = serviceError(body?.detail);
  } catch {
    /* not JSON */
  }
  if (explained) return explained;
  if (res.status === 429) return new ChatApiError("service", RATE_LIMIT_MESSAGE_AR, true, "rate_limited");
  return new ChatApiError("general");
}

export async function askLegalAssistant(
  question: string,
  conversationId: string | null,
  token: string | null,
  signal?: AbortSignal,
  audience: ChatAudience = "client",
): Promise<{ conversationId: string; fields: AssistantFields }> {
  let res: Response;
  try {
    res = await fetch(`${API_URL}/${audience}/chat`, {
      method: "POST",
      signal,
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: JSON.stringify({ question, ...(conversationId ? { conversation_id: conversationId } : {}) }),
    });
  } catch (err) {
    if ((err as Error)?.name === "AbortError") throw err;
    throw new ChatApiError("network");
  }
  if (!res.ok) throw await failure(res);
  const data = (await res.json()) as ChatResponse;
  return { conversationId: data.conversation_id, fields: toAssistantFields(data.reply) };
}

export interface StreamHandlers {
  /** The conversation the question was saved in (sent first). */
  onStarted?: (conversationId: string) => void;
  /** One more sentence of the answer, already checked against the sources. */
  onClaim?: (claim: ChatClaim) => void;
}

/**
 * Ask with progress (SCRUM-462): the answer arrives sentence by sentence while
 * the model writes it; the citations come with the final reply.
 */
export async function askLegalAssistantStream(
  question: string,
  conversationId: string | null,
  token: string | null,
  handlers: StreamHandlers,
  signal?: AbortSignal,
  audience: ChatAudience = "client",
): Promise<{ conversationId: string; fields: AssistantFields }> {
  let res: Response;
  try {
    res = await fetch(`${API_URL}/${audience}/chat/stream`, {
      method: "POST",
      signal,
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: JSON.stringify({ question, ...(conversationId ? { conversation_id: conversationId } : {}) }),
    });
  } catch (err) {
    if ((err as Error)?.name === "AbortError") throw err;
    throw new ChatApiError("network");
  }
  if (!res.ok) throw await failure(res);
  if (!res.body) throw new ChatApiError("general");

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let started = conversationId ?? "";
  try {
    for (;;) {
      let chunk: ReadableStreamReadResult<Uint8Array>;
      try {
        chunk = await reader.read();
      } catch (err) {
        // Only a failed read is a connection problem (SCRUM-617).
        if ((err as Error)?.name === "AbortError") throw err;
        throw new ChatApiError("network");
      }
      const { value, done } = chunk;
      buffer += decoder.decode(value ?? new Uint8Array(), { stream: !done });
      let newline: number;
      while ((newline = buffer.indexOf("\n")) >= 0) {
        const line = buffer.slice(0, newline).trim();
        buffer = buffer.slice(newline + 1);
        if (!line) continue;
        const event = JSON.parse(line) as
          | { type: "started"; conversation_id: string }
          | { type: "claim"; claim: { text: string; source_ids: string[]; supported: boolean } }
          | { type: "reply"; reply: ReplyResponse }
          // The model failed after the answer started: a short Arabic message.
          | { type: "error"; error: ServiceError };
        if (event.type === "started") {
          started = event.conversation_id;
          handlers.onStarted?.(started);
        } else if (event.type === "claim") {
          handlers.onClaim?.({
            text: event.claim.text,
            sourceIds: event.claim.source_ids,
            supported: event.claim.supported,
          });
        } else if (event.type === "reply") {
          return { conversationId: started, fields: toAssistantFields(event.reply) };
        } else if (event.type === "error") {
          throw serviceError(event.error) ?? new ChatApiError("general");
        }
      }
      if (done) break;
    }
  } catch (err) {
    if ((err as Error)?.name === "AbortError" || err instanceof ChatApiError) throw err;
    // A malformed line or reply is the server's fault, not the connection's
    // (SCRUM-617): the general error, not "check your connection".
    throw new ChatApiError("general");
  } finally {
    // Release the connection on every way out: reply, error event, bad line,
    // end of stream (SCRUM-615, SCRUM-617). Not awaited, so a slow or failing
    // cancel never delays the answer or hides the message.
    reader.cancel().catch(() => {});
  }
  // The stream ended without a reply (server stopped mid-answer).
  throw new ChatApiError("general");
}
