"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { ConsentGate } from "@/components/legal/consent-gate";
import { Alert, ButtonLink, ErrorState, LoadingState } from "@/components/ui";
import { useAuth } from "@/lib/auth/auth-context";
import { roleHome } from "@/lib/auth/types";
import {
  canContinueRequest,
  claimForLawyerRequest,
  clearLawyerRequest,
  requestMessages,
  type ClaimOutcome,
} from "@/lib/guest/lawyer-request";
import { IntakeError, startIntake, type Intake } from "@/lib/intake/api";
import { intakeErrorMessage } from "@/lib/intake/copy";

/**
 * #393 (SCRUM-540): after login, move the guest's chat to the account, ask for
 * any missing consents, then start the lawyer request from that chat.
 */
export function ContinueLawyerRequest() {
  const { user, token, status, signOut } = useAuth();
  const router = useRouter();
  const [outcome, setOutcome] = useState<ClaimOutcome | null>(null);

  /** Counts visits: Next keeps this page alive when it is left, so an answer
   * or a start from an earlier visit must not carry into the next one. */
  const visit = useRef(0);
  const userId = user?.id;

  const claim = useCallback(async () => {
    if (!token || !userId) return;
    const current = visit.current;
    setOutcome(null);
    const result = await claimForLawyerRequest(token, userId);
    if (visit.current !== current) return;
    if (result.status === "login_required") signOut(); // the effect below goes to /login
    else if (result.status === "not_client") router.replace("/");
    else setOutcome(result);
  }, [token, userId, signOut, router]);

  useEffect(
    () => () => {
      visit.current += 1;
      setOutcome(null);
    },
    [],
  );

  useEffect(() => {
    if (status === "loading") return;
    if (status === "unauthenticated") router.replace("/login");
    else if (!user || !canContinueRequest(user)) router.replace(user ? roleHome[user.role] : "/");
    // eslint-disable-next-line react-hooks/set-state-in-effect
    else void claim();
  }, [status, user, router, claim]);

  if (outcome?.status === "chat_expired") {
    return (
      <Alert tone="warning" title="انتهت محادثتك السابقة">
        <p>
          سجّلت الدخول بنجاح، لكن جلسة الزائر انتهت ولم نتمكن من نقل المحادثة. اسأل المساعد مرة أخرى من حسابك، ثم اطلب
          محاميًا.
        </p>
        <ButtonLink href="/client/assistant" size="sm" className="mt-3">
          فتح المساعد القانوني
        </ButtonLink>
      </Alert>
    );
  }
  if (outcome?.status === "retry") {
    return (
      <ErrorState
        title="تعذّر نقل محادثتك إلى حسابك"
        description={
          outcome.messageAr ??
          (outcome.network
            ? "تعذّر الاتصال بالخادم. محادثتك ما زالت محفوظة؛ تحقّق من اتصالك وحاول مرة أخرى."
            : "حدث خطأ غير متوقع. محادثتك ما زالت محفوظة؛ حاول مرة أخرى.")
        }
        onRetry={() => void claim()}
      />
    );
  }
  if (outcome?.status === "claimed") {
    return (
      <ConsentGate>
        <StartRequest conversationId={outcome.conversationId} />
      </ConsentGate>
    );
  }
  return <LoadingState label="جارٍ نقل محادثتك إلى حسابك…" className="py-16" />;
}

/** One start at a time per chat and login, so a double mount (React Strict Mode) starts one request. */
let starting: { key: string; intake: Promise<Intake> } | null = null;

function startOnce(token: string | null, conversationId: string | null): Promise<Intake> {
  const key = `${token} ${conversationId}`;
  if (starting?.key !== key) {
    const entry = {
      key,
      intake: startIntake({ token, conversationId, messages: requestMessages() }).finally(() => {
        if (starting === entry) starting = null;
      }),
    };
    starting = entry;
  }
  return starting.intake;
}

function StartRequest({ conversationId }: { conversationId: string | null }) {
  const { token, signOut } = useAuth();
  const router = useRouter();
  const [error, setError] = useState<{ message: string; retryable: boolean } | null>(null);

  const active = useRef(false);

  const start = useCallback(async () => {
    setError(null);
    try {
      const intake = await startOnce(token, conversationId);
      if (!active.current) return; // the user left this page
      clearLawyerRequest();
      router.replace(`/client/requests/${intake.id}`);
    } catch (err) {
      if (!active.current) return;
      // Log in again, then continue from here: the chat is already moved.
      if (err instanceof IntakeError && err.code === "unauthorized") signOut();
      else
        setError({
          message: intakeErrorMessage(err),
          retryable: !(err instanceof IntakeError && err.retryable === false),
        });
    }
  }, [token, conversationId, router, signOut]);

  useEffect(() => {
    active.current = true;
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void start();
    return () => {
      active.current = false;
    };
  }, [start]);

  if (!error) return <LoadingState label="جارٍ بدء طلب المحامي…" className="py-16" />;
  return (
    <div className="space-y-4 text-center">
      <ErrorState
        title="تعذّر بدء طلب المحامي"
        description={error.message}
        onRetry={error.retryable ? () => void start() : undefined}
      />
      <ButtonLink href="/client" variant="ghost" size="sm" onClick={clearLawyerRequest}>
        الذهاب إلى الصفحة الرئيسية
      </ButtonLink>
    </div>
  );
}
