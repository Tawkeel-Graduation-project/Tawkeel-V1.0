"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { Mail, RotateCw } from "lucide-react";
import { Alert, Button, ButtonLink, LoadingState, TextField } from "@/components/ui";
import { AuthLayout } from "@/components/auth/auth-layout";
import {
  EMAIL_SENT_MESSAGE,
  EmailFlowError,
  emailFlowErrorMessage,
  resendVerification,
  takeTokenFromLocation,
  verifyEmail,
} from "@/lib/auth/account-email";
import { useAuth } from "@/lib/auth/auth-context";
import { roleHome } from "@/lib/auth/types";
import { isEmail } from "@/lib/auth/validation";

type State = "verifying" | "verified" | "invalid" | "error";

/**
 * Opened from the verification email (SCRUM-563). Sends the token once, then
 * shows the result. A bad or used link offers to send a new one.
 */
export default function VerifyEmailPage() {
  const { user } = useAuth();
  // undefined: not read yet; null: the link had no token.
  const tokenRef = useRef<string | null | undefined>(undefined);
  // The token works once: don't send it twice when dev mode runs effects twice.
  const sentRef = useRef(false);
  const [state, setState] = useState<State>("verifying");
  const [errorText, setErrorText] = useState("");

  const run = useCallback(async (token: string) => {
    setState("verifying");
    try {
      await verifyEmail(token);
      tokenRef.current = null;
      setState("verified");
    } catch (err) {
      if (err instanceof EmailFlowError && (err.code === "invalid_token" || err.code === "invalid")) {
        tokenRef.current = null;
        setState("invalid");
      } else {
        // Network or rate limit: the token may still be good, so allow a retry.
        setErrorText(emailFlowErrorMessage(err));
        setState("error");
      }
    }
  }, []);

  useEffect(() => {
    if (tokenRef.current === undefined) tokenRef.current = takeTokenFromLocation(window.location, window.history);
    if (sentRef.current) return;
    sentRef.current = true;
    const token = tokenRef.current;
    if (token) void run(token);
    // The token is only in the address bar, which the server render can't read.
    else setState("invalid");
  }, [run]);

  return (
    <AuthLayout
      allowSignedIn
      title="تأكيد البريد الإلكتروني"
      footer={
        user || state === "verified" ? null : (
          <Link href="/login" className="font-semibold text-primary hover:underline">
            العودة إلى تسجيل الدخول
          </Link>
        )
      }
    >
      {state === "verifying" ? (
        <LoadingState label="جارٍ تأكيد بريدك الإلكتروني…" />
      ) : state === "verified" ? (
        <div className="space-y-4">
          <Alert tone="success" title="تم التأكيد">
            تم تأكيد بريدك الإلكتروني بنجاح.
          </Alert>
          <ButtonLink href={user ? roleHome[user.role] : "/login"} size="lg" className="w-full">
            {user ? "المتابعة إلى حسابك" : "تسجيل الدخول"}
          </ButtonLink>
        </div>
      ) : state === "error" ? (
        <div className="space-y-4">
          <Alert tone="danger">{errorText}</Alert>
          <Button
            size="lg"
            className="w-full"
            icon={<RotateCw aria-hidden className="size-5" />}
            onClick={() => tokenRef.current && void run(tokenRef.current)}
          >
            إعادة المحاولة
          </Button>
        </div>
      ) : (
        <div className="space-y-6">
          <Alert tone="danger" title="الرابط غير صالح">
            {emailFlowErrorMessage(new EmailFlowError("invalid_token"))}
          </Alert>
          <ResendForm initialEmail={user?.email ?? ""} />
        </div>
      )}
    </AuthLayout>
  );
}

/** Ask for a new verification link. Same answer for any email (SCRUM-499). */
function ResendForm({ initialEmail }: { initialEmail: string }) {
  const [email, setEmail] = useState(initialEmail);
  const [error, setError] = useState<string | undefined>();
  const [formError, setFormError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [sent, setSent] = useState(false);

  async function onSubmit(ev: React.FormEvent) {
    ev.preventDefault();
    setFormError(null);
    const value = email.trim();
    const e = !value ? "أدخل بريدك الإلكتروني." : !isEmail(value) ? "أدخل بريدًا إلكترونيًا صحيحًا." : undefined;
    setError(e);
    if (e) return;

    setSubmitting(true);
    try {
      await resendVerification(value);
      setSent(true);
    } catch (err) {
      setFormError(emailFlowErrorMessage(err));
    } finally {
      setSubmitting(false);
    }
  }

  if (sent) {
    return (
      <Alert tone="success" title="تحقّق من بريدك">
        {EMAIL_SENT_MESSAGE}
      </Alert>
    );
  }

  return (
    <form noValidate onSubmit={onSubmit} className="space-y-4">
      {formError ? <Alert tone="danger">{formError}</Alert> : null}
      <TextField
        label="البريد الإلكتروني"
        name="email"
        type="email"
        autoComplete="email"
        inputMode="email"
        dir="ltr"
        className="text-right"
        placeholder="name@example.com"
        required
        value={email}
        onChange={(e) => setEmail(e.target.value)}
        error={error}
      />
      <Button
        type="submit"
        size="lg"
        variant="secondary"
        className="w-full"
        loading={submitting}
        icon={<Mail aria-hidden className="size-5" />}
      >
        {submitting ? "جارٍ الإرسال…" : "إرسال رابط تأكيد جديد"}
      </Button>
    </form>
  );
}
