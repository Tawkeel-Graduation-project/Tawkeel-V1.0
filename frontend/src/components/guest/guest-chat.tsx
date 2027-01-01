"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ChatScreen } from "@/components/chat/chat-screen";
import { Alert, ErrorState, LoadingState } from "@/components/ui";
import { useAuth } from "@/lib/auth/auth-context";
import { clearGuestToken, ensureGuestSession, GuestError, readGuestToken } from "@/lib/guest/session";
import { GuestNotice } from "./guest-notice";

type State =
  | { status: "starting" }
  | { status: "error"; message?: string; retryable: boolean }
  | { status: "notice"; token: string }
  | { status: "ready"; token: string };

/**
 * SCRUM-539: the legal assistant for guests (story SCRUM-489). Starts or
 * resumes the tab's guest session, asks for the guest notice once per
 * session, then shows the normal chat in guest mode.
 *
 * When the session ends (guest 401), the token and the chat are dropped, a new
 * session starts, and the guest is told the earlier chat expired
 * (docs/auth.md, "Frontend on a guest 401").
 */
export function GuestChat() {
  const { status: authStatus } = useAuth();
  const [state, setState] = useState<State>({ status: "starting" });
  const [expired, setExpired] = useState(false);
  /** Bumped when a session ends, so the chat starts empty. */
  const [chatKey, setChatKey] = useState(0);
  /** The chat has been shown once: keep it mounted (hidden) under the notice. */
  const [unlocked, setUnlocked] = useState(false);

  /** The session the chat on screen belongs to. */
  const shownToken = useRef<string | null>(null);

  const start = useCallback(async () => {
    // Back from the login page (#393): the chat is still here, so keep it on
    // screen while its session is checked. Any other session starts empty.
    const keep = shownToken.current !== null && shownToken.current === readGuestToken();
    if (!keep) {
      setState({ status: "starting" });
      setUnlocked(false);
      setChatKey((k) => k + 1);
    }
    try {
      const result = await ensureGuestSession();
      if (keep && result.token !== shownToken.current) {
        setUnlocked(false);
        setChatKey((k) => k + 1);
      }
      shownToken.current = result.token;
      if (result.expired) setExpired(true);
      setState({ status: result.notice.accepted ? "ready" : "notice", token: result.token });
      if (result.notice.accepted) setUnlocked(true);
    } catch (err) {
      // The chat stays; the next question reports the problem.
      if (keep && readGuestToken() === shownToken.current) return;
      const guestErr = err instanceof GuestError ? err : null;
      setState({
        status: "error",
        message:
          guestErr?.messageAr ??
          (guestErr?.code === "network"
            ? "تعذّر الاتصال بالخادم. تحقّق من اتصالك وحاول مرة أخرى."
            : "تعذّر بدء جلسة الزائر. حاول مرة أخرى بعد قليل."),
        retryable: guestErr?.retryable ?? true,
      });
    }
  }, []);

  // Signed-in users leave this page. Starting here would replace an ended
  // session, and the client would not be told their chat is gone (#398).
  const isGuest = authStatus === "unauthenticated";
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    if (isGuest) void start();
  }, [isGuest, start]);

  const onSessionInvalid = useCallback(() => {
    clearGuestToken();
    setExpired(true);
    setUnlocked(false);
    setChatKey((k) => k + 1);
    void start();
  }, [start]);

  const onNoticeRequired = useCallback(() => {
    setState((s) => (s.status === "ready" ? { status: "notice", token: s.token } : s));
  }, []);

  const onAccepted = useCallback(() => {
    setState((s) => (s.status === "notice" ? { status: "ready", token: s.token } : s));
    setUnlocked(true);
  }, []);

  const token = state.status === "ready" || state.status === "notice" ? state.token : null;
  const showNotice = state.status === "notice";
  const guest = useMemo(
    () => (token ? { token, onSessionInvalid, onNoticeRequired } : null),
    [token, onSessionInvalid, onNoticeRequired],
  );

  return (
    <div className="space-y-4">
      {expired ? (
        <Alert tone="warning" title="انتهت جلستك السابقة">
          حُذفت محادثتك السابقة بعد انتهاء جلسة الزائر. يمكنك البدء من جديد.
        </Alert>
      ) : null}

      {state.status === "starting" ? <LoadingState label="جارٍ تجهيز المساعد…" className="py-16" /> : null}
      {state.status === "error" ? (
        <ErrorState
          title="تعذّر بدء المحادثة"
          description={state.message}
          onRetry={state.retryable ? () => void start() : undefined}
        />
      ) : null}

      {showNotice && token ? (
        <GuestNotice token={token} onAccepted={onAccepted} onSessionInvalid={onSessionInvalid} />
      ) : null}

      {/* The callbacks in `guest` read shownToken when called, never while rendering. */}
      {/* eslint-disable-next-line react-hooks/refs */}
      {unlocked && guest ? (
        <div hidden={showNotice} inert={showNotice}>
          {/* Below the page header (4rem), the guest line and the padding. */}
          <ChatScreen key={chatKey} guest={guest} heightClassName="h-[calc(100dvh-10rem)] sm:h-[calc(100dvh-9rem)]" />
        </div>
      ) : null}
    </div>
  );
}
