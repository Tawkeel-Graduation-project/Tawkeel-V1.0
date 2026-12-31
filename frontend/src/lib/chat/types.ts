export interface Citation {
  id: string;
  sourceType: string;
  sourceName: string;
  articleNumber?: string;
  title?: string;
  /** The law's own words; empty when the article is repealed. */
  text: string;
  /** Our notes: what repealed, changed or limited the article. Never quote them as law. */
  notes?: string[];
  url?: string;
}

/**
 * Reply kinds sent by the backend (`services/rag/presenter.py`, `ReplyKind`).
 * Keep in sync: the frontend relies on these exact codes.
 */
export type ChatReplyKind =
  | "answered"
  | "clarification"
  | "no_source"
  | "invalid_question"
  | "temporarily_unavailable"
  | "answer_failed";

/** Failure kinds shown with <ChatErrorMessage />. "network"/"general" are client-side. */
export type ChatErrorType =
  | "network"
  | "general"
  | "invalid_question"
  | "temporarily_unavailable"
  | "answer_failed";

/** A notice attached to a reply (backend `UserNotice`, camelCased). */
export interface ChatNotice {
  kind: ChatReplyKind;
  message?: string;
  retryable?: boolean;
  showLawyerCta?: boolean;
}

/** One statement of an answer; `supported: false` means no source backs it. */
export interface ChatClaim {
  text: string;
  sourceIds?: string[];
  supported?: boolean;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  citations?: Citation[];
  createdAt: number;
  status?: "complete" | "streaming" | "error";
  hasNoSource?: boolean;
  errorType?: ChatErrorType;
  errorMessage?: string;
  /** Replaces the error box's default title for its type (SCRUM-527). */
  errorTitle?: string;
  /** When present, rendered one per line instead of `content`. */
  claims?: ChatClaim[];
  hasUnsupportedClaims?: boolean;
  clarificationQuestion?: string;
  notice?: ChatNotice;
}

export type ChatStatus = "idle" | "loading" | "streaming" | "error";

export interface SuggestedQuestion {
  id: string;
  category: string;
  question: string;
}

/**
 * Starter questions on the empty chat screen. Written the way a normal client
 * would ask: no article numbers and no legal terms. They are labor questions
 * because labor law is the corpus loaded so far (SCRUM-460), so the real
 * assistant can answer them from sources.
 */
export const SUGGESTED_QUESTIONS: SuggestedQuestion[] = [
  {
    id: "fired-no-notice",
    category: "الفصل من الشغل",
    question: "صاحب الشغل فصلني من غير ما يبلغني قبلها، ليا حق في إيه؟",
  },
  {
    id: "annual-leave",
    category: "الإجازات",
    question: "ليا كام يوم إجازة في السنة؟",
  },
  {
    id: "salary-deduction",
    category: "المرتب",
    question: "ينفع صاحب الشغل يخصم من مرتبي؟",
  },
  {
    // Replaced "مرتبي اتأخر…" (1 Dec): its everyday wording didn't reach the
    // right article (confidence below RETRIEVAL_MIN_SCORE), so a suggested
    // question answered "no source". Keep backend/scripts/warm_answer_cache.py
    // in sync.
    id: "probation",
    category: "فترة الاختبار",
    question: "فترة الاختبار في الشغل ممكن تطول قد إيه؟",
  },
];
