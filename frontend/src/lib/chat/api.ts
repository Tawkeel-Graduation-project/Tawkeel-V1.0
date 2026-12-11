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
 */

import type { ChatClaim, ChatErrorType, ChatMessage, ChatNotice, ChatReplyKind, Citation } from "./types";
import { noticeConsentRequired } from "@/lib/legal/api";
import { RATE_LIMIT_MESSAGE_AR } from "@/lib/errors";

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

/** True when answers come from the real legal assistant. */
export const chatUsesBackend = Boolean(API_URL);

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

/**
 * Thrown when no answer came back. `message` is the kind: "network",
 * "unauthorized", "general", or "service" for a failure the backend explained
 * in Arabic (SCRUM-527): the stream's last `error` event, or a 503
 * `budget_exceeded` / 429 `user_limit_reached` body. Then `messageAr` is
 * shown as is and `retryable` decides whether "retry" is offered.
 */
export class ChatApiError extends Error {
  constructor(
    kind: "network" | "unauthorized" | "general" | "service",
    public messageAr?: string,
    public retryable?: boolean,
    public code?: string,
  ) {
    super(kind);
  }
}

interface ServiceError {
  code?: unknown;
  message_ar?: unknown;
  retryable?: unknown;
}

/** A backend-explained failure, or null if `data` isn't one. */
function serviceError(data: ServiceError | null | undefined): ChatApiError | null {
  if (!data || typeof data.message_ar !== "string" || !data.message_ar.trim()) return null;
  return new ChatApiError(
    "service",
    data.message_ar,
    typeof data.retryable === "boolean" ? data.retryable : undefined,
    typeof data.code === "string" ? data.code : undefined,
  );
}

/** The error for a failed response: the backend's Arabic message when it sent one. */
async function failure(res: Response): Promise<ChatApiError> {
  await noticeConsentRequired(res);
  if (res.status === 401) return new ChatApiError("unauthorized");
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
): Promise<{ conversationId: string; fields: AssistantFields }> {
  let res: Response;
  try {
    res = await fetch(`${API_URL}/client/chat`, {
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
): Promise<{ conversationId: string; fields: AssistantFields }> {
  let res: Response;
  try {
    res = await fetch(`${API_URL}/client/chat/stream`, {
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
      const { value, done } = await reader.read();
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
    throw new ChatApiError("network");
  }
  // The stream ended without a reply (server stopped mid-answer).
  throw new ChatApiError("general");
}
