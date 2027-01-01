"use client";

import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { useRouter } from "next/navigation";
import { AlertCircle, ArrowDown, Briefcase, RotateCcw, Scale, WifiOff } from "lucide-react";
import type { ChatMessage, ChatStatus, Citation } from "@/lib/chat/types";
import { streamLegalResponse } from "@/lib/chat/mock-stream";
import { ChatApiError, askLegalAssistantStream, chatUsesBackend, failedFields, showsErrorBar } from "@/lib/chat/api";
import { balanceAfterFailure, creditsLabel, newQuestionKey } from "@/lib/chat/credits";
import { useCredits } from "@/lib/chat/use-credits";
import { useAuth } from "@/lib/auth/auth-context";
import { rememberGuestChat, type KeptChat } from "@/lib/guest/keep-chat";
import { saveLawyerRequest } from "@/lib/guest/lawyer-request";
import { refreshGuestSession } from "@/lib/guest/session";
import { IntakeError, startIntake } from "@/lib/intake/api";
import { intakeErrorCopy, intakeErrorMessage } from "@/lib/intake/copy";
import { Alert, Button } from "@/components/ui";
import { ChatEmptyState } from "./chat-empty-state";
import { ChatInput } from "./chat-input";
import { ChatMessageItem } from "./chat-message-item";
import { ChatTypingIndicator } from "./chat-typing-indicator";
import { CreditsExhausted } from "./credits-exhausted";
import { DisclaimerBanner } from "./disclaimer-banner";
import { RequestLawyerDialog } from "./request-lawyer-dialog";
import { SourcePanel } from "./source-panel";

function subscribeOnline(callback: () => void) {
  window.addEventListener("online", callback);
  window.addEventListener("offline", callback);
  return () => {
    window.removeEventListener("online", callback);
    window.removeEventListener("offline", callback);
  };
}

function getSnapshot() {
  return navigator.onLine;
}

function getServerSnapshot() {
  return true;
}

/** A finished assistant reply that actually answers (not an error, no-source or clarification). */
function isAnswer(m: ChatMessage) {
  return (
    m.role === "assistant" &&
    m.status === "complete" &&
    !m.hasNoSource &&
    m.notice?.kind !== "clarification" &&
    !m.clarificationQuestion &&
    (m.content.trim().length > 0 || (m.claims?.length ?? 0) > 0)
  );
}

/**
 * Guest mode (SCRUM-539): questions go to /guest with the guest token, and
 * "Request a lawyer" first asks for an account (#393, SCRUM-540).
 */
export interface GuestChatOptions {
  token: string;
  /** The guest session ended (401): the parent starts a new one. */
  onSessionInvalid: () => void;
  /** The guest notice is not accepted (403): the parent shows it again. */
  onNoticeRequired: () => void;
}

export function ChatScreen({
  guest,
  keptChat,
  heightClassName = "h-[calc(100vh-8.5rem)]",
}: {
  guest?: GuestChatOptions;
  /** Opens with the chat the client kept from their guest session (#398). */
  keptChat?: KeptChat | null;
  /** The chat fills this height (default: inside the app shell). */
  heightClassName?: string;
} = {}) {
  const isOnline = useSyncExternalStore(subscribeOnline, getSnapshot, getServerSnapshot);
  const isOffline = !isOnline;
  const router = useRouter();
  const { token: userToken } = useAuth();
  const token = guest ? guest.token : userToken;
  const { credits, exhausted, setBalance, setExhausted, refresh, recheck } = useCredits(
    guest ? null : userToken,
  );

  const [messages, setMessages] = useState<ChatMessage[]>(keptChat?.messages ?? []);
  const [input, setInput] = useState("");
  const [status, setStatus] = useState<ChatStatus>("idle");
  const [errorText, setErrorText] = useState<string | null>(null);
  const [lastQuery, setLastQuery] = useState<string>("");
  const [showScrollBottom, setShowScrollBottom] = useState(false);

  // Source passage panel state
  const [selectedCitation, setSelectedCitation] = useState<Citation | null>(null);
  const [activeCitationsList, setActiveCitationsList] = useState<Citation[]>([]);

  // "Request a Lawyer" (SCRUM-330)
  const [requestOpen, setRequestOpen] = useState(false);
  const [requestLoading, setRequestLoading] = useState(false);
  const [requestError, setRequestError] = useState<string | null>(null);
  // False when starting the request failed in a way a retry can't fix
  // (e.g. the AI budget is used up): the dialog then offers no retry.
  const [requestRetryable, setRequestRetryable] = useState(true);
  /** Returned by the first start, so a second click reuses the same intake. */
  const [intakeConversationId, setIntakeConversationId] = useState<string | null>(
    keptChat?.conversationId ?? null,
  );

  // A login from this tab asks whether to keep this chat (#398). With the
  // backend, a chat exists once it has an id. "New chat" doesn't undo that.
  const guestToken = guest?.token;
  useEffect(() => {
    const asked = chatUsesBackend ? intakeConversationId !== null : messages.length > 0;
    if (guestToken && asked) rememberGuestChat(guestToken, intakeConversationId, messages);
  }, [guestToken, intakeConversationId, messages]);

  const latestAnswerId = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (isAnswer(messages[i])) return messages[i].id;
    }
    return null;
  }, [messages]);
  const isBusy = status === "loading" || status === "streaming";
  // The last question is charged before its answer: let the answer finish first.
  const showExhausted = exhausted && !isBusy;

  const abortControllerRef = useRef<AbortController | null>(null);
  /** The failed question's Idempotency-Key: a retry sends it again (SCRUM-543). */
  const retryKeyRef = useRef<string | null>(null);
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const messagesEndRef = useRef<HTMLDivElement>(null);

  // Auto-scroll to bottom smoothly
  const scrollToBottom = useCallback((behavior: ScrollBehavior = "smooth") => {
    const el = scrollContainerRef.current;
    if (el) el.scrollTo({ top: el.scrollHeight, behavior });
    else messagesEndRef.current?.scrollIntoView({ behavior });
    // We are at the bottom now; the scroll handler confirms once it settles.
    setShowScrollBottom(false);
  }, []);

  // Monitor user scroll position to toggle "scroll to bottom" button
  function handleScroll() {
    const el = scrollContainerRef.current;
    if (!el) return;
    const isNearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 120;
    setShowScrollBottom(!isNearBottom);
  }

  // Scroll to bottom on status or messages change if already near bottom
  useEffect(() => {
    const el = scrollContainerRef.current;
    if (!el) return;
    const isNearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 240;
    if (isNearBottom || status === "loading") {
      scrollToBottom(status === "streaming" ? "auto" : "smooth");
    }
  }, [messages, status, scrollToBottom]);

  // The out-of-credits card takes room from the messages: keep the last answer in view.
  useEffect(() => {
    const el = scrollContainerRef.current;
    if (showExhausted && el) el.scrollTo({ top: el.scrollHeight });
  }, [showExhausted]);

  const mountedRef = useRef(false);
  // Clean up abort controller on unmount
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortControllerRef.current?.abort();
    };
  }, []);

  const handleStopStream = useCallback(() => {
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
      abortControllerRef.current = null;
    }
    setStatus("idle");
    setMessages((prev) =>
      prev.map((msg) => (msg.status === "streaming" ? { ...msg, status: "complete" } : msg)),
    );
  }, []);

  const handleSelectCitation = useCallback(
    (citation: Citation, allCitations: Citation[]) => {
      setSelectedCitation(citation);
      setActiveCitationsList(allCitations);
    },
    [],
  );

  const handleSendMessage = useCallback(
    async (textToSend?: string, isRetry = false) => {
      const query = (textToSend ?? input).trim();
      if (!query || exhausted || status === "loading" || status === "streaming") return;

      if (isOffline) {
        setErrorText("تعذّر إرسال السؤال؛ أنت غير متصل بالإنترنت حالياً.");
        return;
      }

      setInput("");
      setErrorText(null);
      setLastQuery(query);

      // Create and append user message
      const userMessage: ChatMessage = {
        id: `user-${Date.now()}`,
        role: "user",
        content: query,
        createdAt: Date.now(),
        status: "complete",
      };

      // Create placeholder assistant message
      const assistantId = `assistant-${Date.now() + 1}`;
      const assistantMessage: ChatMessage = {
        id: assistantId,
        role: "assistant",
        content: "",
        citations: [],
        createdAt: Date.now() + 1,
        status: "streaming",
      };

      // The real assistant answers in one piece, so only the typing indicator
      // shows while waiting; the placeholder bubble is for practice-mode streaming.
      setMessages((prev) =>
        chatUsesBackend ? [...prev, userMessage] : [...prev, userMessage, assistantMessage],
      );
      setStatus("loading");

      // Setup abort controller for streaming cancellation
      const controller = new AbortController();
      abortControllerRef.current = controller;

      // Real legal assistant (SCRUM-462): one answer per request, saved in the
      // client's conversation, which "Request a Lawyer" then reuses.
      if (chatUsesBackend) {
        const key = (isRetry && retryKeyRef.current) || newQuestionKey();
        retryKeyRef.current = key;
        let afterCharge: number | null = null;
        let sawSentence = false;
        try {
          const { conversationId, fields, creditsRemaining } = await askLegalAssistantStream(
            query,
            intakeConversationId,
            token,
            {
              onStarted: (id, remaining) => {
                setIntakeConversationId(id);
                setBalance(remaining);
                afterCharge = remaining ?? null;
              },
              // Show each sentence as soon as it is written and checked; the
              // citations come with the final answer below.
              onClaim: (claim) => {
                sawSentence = true;
                setStatus("streaming");
                setMessages((prev) => {
                  const current = prev.find((m) => m.id === assistantId) ?? assistantMessage;
                  const claims = [...(current.claims ?? []), claim];
                  const updated = { ...current, claims, content: claims.map((c) => c.text).join("\n") };
                  return prev.some((m) => m.id === assistantId)
                    ? prev.map((m) => (m.id === assistantId ? updated : m))
                    : [...prev, updated];
                });
              },
            },
            controller.signal,
            guest ? "guest" : "client",
            key,
          );
          setBalance(creditsRemaining);
          // Answered, so this key is used up. A failed reply keeps it for a retry.
          if (fields.status !== "error") retryKeyRef.current = null;
          setIntakeConversationId(conversationId);
          const answer = { ...assistantMessage, ...fields, createdAt: Date.now() };
          setMessages((prev) =>
            prev.some((m) => m.id === assistantId)
              ? prev.map((m) => (m.id === assistantId ? answer : m))
              : [...prev, answer],
          );
          setStatus("idle");
        } catch (err) {
          const balance = balanceAfterFailure(afterCharge, sawSentence, err);
          if (balance !== null) setBalance(balance);
          if (err instanceof ChatApiError && err.message === "credits_exhausted") {
            // Nothing was asked: the card above the box says why, and the
            // question goes back into the box.
            setExhausted(err.resetsAt);
            setInput(query);
            setMessages((prev) => prev.filter((m) => m.id !== userMessage.id));
            setStatus("idle");
          } else if ((err as Error)?.name === "AbortError") {
            retryKeyRef.current = null;
            setStatus("idle");
            setMessages((prev) => prev.filter((m) => m.id !== assistantId));
          } else {
            // SCRUM-527 / SCRUM-615: the backend's own Arabic message is shown
            // as is, with the title and actions its code calls for.
            const fields = failedFields(err);
            // Already charged under this key: a retry is a new question.
            const duplicate = err instanceof ChatApiError && err.message === "duplicate_request";
            if (duplicate) retryKeyRef.current = null;
            // The count may be behind here: the server knows.
            if (duplicate || (err as Error)?.message === "general") refresh();
            setStatus("error");
            setErrorText(fields.errorMessage);
            // Sentences already streamed are dropped on purpose: their
            // citations only come with the final reply, and an answer is
            // never shown without its sources.
            const failed: ChatMessage = { ...assistantMessage, status: "error", ...fields };
            setMessages((prev) =>
              prev.some((m) => m.id === assistantId)
                ? prev.map((m) => (m.id === assistantId ? failed : m))
                : [...prev, failed],
            );
            if (guest && err instanceof ChatApiError) {
              if (err.message === "guest_session_invalid") guest.onSessionInvalid();
              else if (err.message === "notice_required") guest.onNoticeRequired();
            }
          }
        } finally {
          abortControllerRef.current = null;
        }
        return;
      }

      try {
        await streamLegalResponse(
          query,
          {
            onChunk: (accumulated) => {
              setStatus("streaming");
              setMessages((prev) =>
                prev.map((msg) =>
                  msg.id === assistantId
                    ? { ...msg, content: accumulated, status: "streaming" }
                    : msg,
                ),
              );
            },
            onFinish: (finalText, citations: Citation[], hasNoSource?: boolean) => {
              setStatus("idle");
              setMessages((prev) =>
                prev.map((msg) =>
                  msg.id === assistantId
                    ? {
                        ...msg,
                        content: finalText,
                        citations,
                        status: "complete",
                        hasNoSource: Boolean(hasNoSource),
                      }
                    : msg,
                ),
              );
              abortControllerRef.current = null;
            },
            onError: (err) => {
              if (err.message === "aborted") {
                setStatus("idle");
                setMessages((prev) =>
                  prev.map((msg) =>
                    msg.id === assistantId ? { ...msg, status: "complete" } : msg,
                  ),
                );
              } else {
                setStatus("error");
                const isNetErr = err.message === "network";
                const msg = isNetErr
                  ? "تعذّر الاتصال بخادم الاسترجاع القانوني. يرجى التحقق من اتصالك بالإنترنت."
                  : "حدث خطأ غير متوقع أثناء معالجة السؤال القانوني.";
                setErrorText(msg);
                setMessages((prev) =>
                  prev.map((m) =>
                    m.id === assistantId
                      ? {
                          ...m,
                          status: "error",
                          errorType: isNetErr ? "network" : "general",
                          errorMessage: msg,
                        }
                      : m,
                  ),
                );
              }
              abortControllerRef.current = null;
            },
          },
          controller.signal,
        );
      } catch (err: unknown) {
        if ((err as Error)?.name !== "AbortError") {
          setStatus("error");
          setErrorText("حدث خطأ في الاتصال بنظام الاسترجاع القانوني.");
        }
      }
    },
    [input, status, isOffline, intakeConversationId, token, guest, exhausted, setBalance, setExhausted, refresh],
  );

  function openRequestLawyer() {
    setRequestError(null);
    setRequestRetryable(true);
    setRequestOpen(true);
    if (guest) {
      void refreshGuestSession(guest.token).then((active) => {
        // Already on the login page: a new guest session must not start there.
        if (!active && mountedRef.current) guest.onSessionInvalid();
      });
    }
  }

  function handleGuestAccount(path: "/login" | "/register?role=client") {
    saveLawyerRequest(intakeConversationId, messages);
    setRequestOpen(false); // not still open if they come back
    router.push(path);
  }

  const closeRequestLawyer = useCallback(() => {
    setRequestOpen(false);
    setRequestError(null);
    setRequestRetryable(true);
  }, []);

  async function handleConfirmRequestLawyer() {
    if (isOffline) {
      setRequestError(intakeErrorCopy.network);
      return;
    }
    setRequestLoading(true);
    setRequestError(null);
    try {
      const intake = await startIntake({ token, conversationId: intakeConversationId, messages });
      setIntakeConversationId(intake.conversationId);
      router.push(`/client/requests/${intake.id}`);
    } catch (err) {
      setRequestError(intakeErrorMessage(err));
      setRequestRetryable(!(err instanceof IntakeError && err.retryable === false));
    } finally {
      setRequestLoading(false);
    }
  }

  function handleResetChat() {
    handleStopStream();
    setIntakeConversationId(null);
    setMessages([]);
    setInput("");
    setErrorText(null);
    setSelectedCitation(null);
    setActiveCitationsList([]);
  }

  function handleRetry() {
    if (!lastQuery || exhausted) return;
    setErrorText(null);
    // Remove last error assistant message
    setMessages((prev) => prev.filter((m) => m.status !== "error"));
    handleSendMessage(lastQuery, true);
  }

  return (
    <div className={`flex flex-col ${heightClassName} min-h-[550px] w-full max-w-4xl mx-auto`}>
      {/* Header toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-3 border-b border-border/80 pb-3 mb-3 shrink-0">
        <div className="flex items-center gap-2.5">
          <span className="flex size-9 items-center justify-center rounded-xl bg-primary text-primary-foreground">
            <Scale aria-hidden className="size-5" />
          </span>
          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-base font-bold text-foreground">المساعد القانوني</h1>
              <span
                className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium ${
                  isOffline
                    ? "bg-danger-soft text-danger"
                    : "bg-success-soft text-success"
                }`}
              >
                <span
                  className={`size-1.5 rounded-full ${
                    isOffline ? "bg-danger" : "bg-success"
                  }`}
                />
                {isOffline ? "غير متصل" : "متصل بالتشريعات"}
              </span>
            </div>
            <p className="text-xs text-muted">اسأل أي استفسار قانوني مع التوثيق المباشر بالنصوص</p>
          </div>
        </div>

        {messages.length > 0 ? (
          // On phones: a row of their own, full width and 44 px high.
          <div className="flex items-center gap-2 max-sm:w-full">
            {latestAnswerId ? (
              <Button
                size="sm"
                className="max-sm:h-11 max-sm:flex-1"
                onClick={openRequestLawyer}
                disabled={isBusy}
                icon={<Briefcase aria-hidden className="size-3.5" />}
              >
                طلب محامٍ
              </Button>
            ) : null}
            <Button
              size="sm"
              variant="secondary"
              className="max-sm:h-11 max-sm:flex-1"
              onClick={handleResetChat}
              icon={<RotateCcw aria-hidden className="size-3.5" />}
            >
              محادثة جديدة
            </Button>
          </div>
        ) : null}
      </div>

      {/* Network offline alert bar */}
      {isOffline ? (
        <div className="shrink-0 mb-3 rounded-xl border border-danger/30 bg-danger-soft p-3 text-xs text-danger flex items-center justify-between gap-3 shadow-xs">
          <div className="flex items-center gap-2">
            <WifiOff aria-hidden className="size-4 shrink-0" />
            <span>
              أنت غير متصل بالإنترنت حالياً. تم إيقاف الاتصال بمحرك البحث القانوني مؤقتاً.
            </span>
          </div>
        </div>
      ) : null}

      {/* Acceptance Criteria: Disclaimer is ALWAYS visible */}
      <div className="shrink-0 mb-3">
        <DisclaimerBanner />
      </div>

      {/* Above the list, which scrolls to its end when it opens. */}
      {messages.length === 0 && keptChat && intakeConversationId ? (
        <Alert tone="info" title="محادثتك السابقة محفوظة في حسابك" className="mb-3 shrink-0">
          لا يمكن عرض نصها بعد إعادة تحميل الصفحة، لكن سؤالك القادم سيكمل المحادثة نفسها.
        </Alert>
      ) : null}

      {/* Scrollable messages container */}
      <div
        ref={scrollContainerRef}
        onScroll={handleScroll}
        className="scroll-thin relative flex-1 overflow-y-auto px-1 py-2 space-y-4 rounded-xl focus:outline-none focus-visible:ring-2 focus-visible:ring-primary/30"
        tabIndex={0}
        aria-label="سجل المحادثة"
      >
        {messages.length === 0 ? (
          <ChatEmptyState onSelectQuestion={(q) => handleSendMessage(q)} disabled={showExhausted} />
        ) : (
          <>
            {messages.map((message) => (
              <ChatMessageItem
                key={message.id}
                message={message}
                onSelectCitation={handleSelectCitation}
                activeCitationId={selectedCitation?.id}
                onRetry={showExhausted ? undefined : handleRetry}
                onRephrase={showExhausted ? undefined : () => setInput(lastQuery)}
                onRequestLawyer={
                  message.id === latestAnswerId && !isBusy ? openRequestLawyer : undefined
                }
                allowLawyerCta={!guest}
              />
            ))}

            {status === "loading" ? <ChatTypingIndicator /> : null}

            {/* The failed answer's own card (ChatErrorMessage) already shows its
                message and only the actions that can help: no second bar for
                that message (SCRUM-615). Other errors, such as the offline
                message after a failed answer, still get the bar. */}
            {showsErrorBar(errorText, messages.at(-1)) ? (
              <div className="flex items-center justify-between gap-3 rounded-xl border border-danger/30 bg-danger-soft p-3 text-sm text-danger">
                <div className="flex items-center gap-2">
                  <AlertCircle aria-hidden className="size-4 shrink-0" />
                  <span>{errorText}</span>
                </div>
                {showExhausted ? null : (
                  <Button size="sm" variant="danger" onClick={handleRetry}>
                    إعادة المحاولة
                  </Button>
                )}
              </div>
            ) : null}

            <div ref={messagesEndRef} />
          </>
        )}

        {/* Scroll to bottom button if user scrolled up (never on the empty welcome screen) */}
        {showScrollBottom && messages.length > 0 ? (
          <button
            type="button"
            onClick={() => scrollToBottom("smooth")}
            className="sticky bottom-2 z-10 mx-auto flex w-fit items-center gap-1.5 rounded-full border border-border bg-surface px-3 py-1.5 text-xs font-semibold text-foreground shadow-lg hover:bg-surface-muted transition"
            aria-label="النزول إلى آخر الرسائل"
          >
            <ArrowDown aria-hidden className="size-3.5 text-primary" />
            <span>رسائل جديدة</span>
          </button>
        ) : null}
      </div>

      {/* Docked bottom input area */}
      <div className="shrink-0 pt-3 border-t border-border/80">
        {credits && showExhausted ? (
          <CreditsExhausted
            isGuest={Boolean(guest)}
            resetsAt={credits.resetsAt}
            onRecheck={recheck}
          />
        ) : credits && credits.balance > 0 ? (
          <p aria-live="polite" className="mb-2 px-1 text-start text-xs text-muted">
            {creditsLabel(credits.balance)}
          </p>
        ) : null}
        {/* A guest can only log in now; a client's box comes back when the month renews. */}
        {guest && showExhausted ? null : (
          <ChatInput
            value={input}
            onChange={setInput}
            onSubmit={() => handleSendMessage()}
            onStop={handleStopStream}
            status={status}
            disabled={isOffline || showExhausted}
          />
        )}
      </div>

      <RequestLawyerDialog
        open={requestOpen}
        loading={requestLoading}
        error={requestError}
        canRetry={requestRetryable}
        onConfirm={handleConfirmRequestLawyer}
        onAccount={guest ? handleGuestAccount : undefined}
        onCancel={closeRequestLawyer}
      />

      {/* Slide-over Source Passage Panel */}
      <SourcePanel
        open={Boolean(selectedCitation)}
        citation={selectedCitation}
        citations={activeCitationsList}
        onClose={() => setSelectedCitation(null)}
        onSelectCitation={(cit) => setSelectedCitation(cit)}
      />
    </div>
  );
}
