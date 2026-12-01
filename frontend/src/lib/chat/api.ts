/**
 * Legal assistant chat API (SCRUM-462, backend SCRUM-461).
 *
 * With NEXT_PUBLIC_API_URL set, questions go to the FastAPI backend:
 *
 *   POST {API}/client/chat  { question, conversation_id? }
 *     200 -> { conversation_id, reply }   reply = services/rag/presenter.py AssistantReply
 *
 * The backend saves the question and the reply in the client's conversation,
 * so "Request a Lawyer" can start from that saved chat. Without a backend the
 * chat keeps the placeholder answers in mock-stream.ts (practice mode).
 */

import type { ChatClaim, ChatErrorType, ChatMessage, ChatNotice, ChatReplyKind, Citation } from "./types";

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

/** Thrown for transport failures: "network", "unauthorized" or "general". */
export class ChatApiError extends Error {}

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
  if (!res.ok) throw new ChatApiError(res.status === 401 ? "unauthorized" : "general");
  const data = (await res.json()) as ChatResponse;
  return { conversationId: data.conversation_id, fields: toAssistantFields(data.reply) };
}
