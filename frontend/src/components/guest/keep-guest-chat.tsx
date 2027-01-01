"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { Alert, Button, ButtonLink, Card, CardBody, LoadingState } from "@/components/ui";
import { useAuth } from "@/lib/auth/auth-context";
import { roleHome } from "@/lib/auth/types";
import {
  forgetGuestChat,
  isKeepingChat,
  keepGuestChat,
  moveRetryMessage,
  readKeptChat,
  shouldAskToKeep,
} from "@/lib/guest/keep-chat";

const ASSISTANT_PATH = "/client/assistant";

type State =
  | { status: "asking"; error?: string }
  | { status: "moving" }
  | { status: "expired" }
  /** Decided: on the way to another page. */
  | { status: "leaving" };

/** #398 (SCRUM-545): after login, ask the client whether to keep their guest chat. */
export function KeepGuestChat() {
  const { user, token, status, signOut } = useAuth();
  const router = useRouter();
  const [state, setState] = useState<State>({ status: "asking" });
  const [ready, setReady] = useState(false);

  /** Counts visits: Next keeps this page alive when it is left, so an answer
   * from an earlier visit must not carry into the next one. */
  const visit = useRef(0);
  useEffect(
    () => () => {
      visit.current += 1;
      setState({ status: "asking" });
      setReady(false);
    },
    [],
  );

  const keep = useCallback(async () => {
    if (!token || !user) return;
    const current = visit.current;
    setState({ status: "moving" });
    const result = await keepGuestChat(token, user.id);
    if (visit.current !== current) return;
    if (result.status === "chat_expired") setState({ status: "expired" });
    else if (result.status === "retry") {
      setState({ status: "asking", error: moveRetryMessage(result) });
    } else {
      setState({ status: "leaving" });
      if (result.status === "kept") router.replace(ASSISTANT_PATH);
      else if (result.status === "not_client") router.replace(roleHome[user.role]);
      else {
        signOut(); // their login ended: they are asked again after the next one
        router.replace("/login");
      }
    }
  }, [token, user, router, signOut]);

  useEffect(() => {
    if (status === "loading" || state.status !== "asking") return;
    if (status === "unauthenticated" || !user) router.replace("/login");
    else if (isKeepingChat(user.id) || shouldAskToKeep(user)) {
      // eslint-disable-next-line react-hooks/set-state-in-effect
      setReady(true);
      // Left and came back while the chat was moving: wait for that answer.
      if (isKeepingChat(user.id)) void keep();
    }
    // Reloaded after "keep": the chat is already in the account.
    else router.replace(readKeptChat(user.id) ? ASSISTANT_PATH : roleHome[user.role]);
  }, [status, user, state.status, router, keep]);

  function discard() {
    setState({ status: "leaving" });
    forgetGuestChat();
    router.replace(roleHome.client);
  }

  if (state.status === "expired") {
    return (
      <>
        <h1 className="sr-only">الاحتفاظ بالمحادثة</h1>
        <Alert tone="warning" title="انتهت محادثتك السابقة">
          <p>سجّلت الدخول بنجاح، لكن جلسة الزائر انتهت ولم نتمكن من نقل المحادثة. يمكنك أن تسأل المساعد من حسابك.</p>
          <ButtonLink href={ASSISTANT_PATH} size="sm" className="mt-3">
            فتح المساعد القانوني
          </ButtonLink>
        </Alert>
      </>
    );
  }
  if (!ready || state.status === "leaving") return <LoadingState label="جارٍ التحميل…" className="py-16" />;

  const moving = state.status === "moving";
  return (
    <Card>
      <CardBody className="space-y-5">
        <div className="space-y-2">
          <h1 className="text-xl font-bold">هل تريد الاحتفاظ بمحادثتك؟</h1>
          <p className="leading-relaxed text-muted">
            توجد محادثة مع المساعد القانوني بدأت في هذا المتصفح قبل تسجيل الدخول. إذا احتفظت بها، ننقل كل محادثات
            جلسة الزائر إلى حسابك وتكمل من حيث توقفت.
          </p>
          <p className="leading-relaxed text-muted">
            إذا لم تكن محادثتك، فلا تحتفظ بها. لن تُنقل إلى حسابك، وستُحذف بعد انتهاء جلسة الزائر.
          </p>
        </div>
        {state.status === "asking" && state.error ? (
          <Alert tone="danger" title="تعذّر نقل محادثتك إلى حسابك">
            {state.error}
          </Alert>
        ) : null}
        <div className="flex flex-wrap gap-2">
          <Button onClick={() => void keep()} loading={moving}>
            الاحتفاظ بالمحادثة
          </Button>
          <Button variant="secondary" onClick={discard} disabled={moving}>
            عدم الاحتفاظ بها
          </Button>
        </div>
      </CardBody>
    </Card>
  );
}
