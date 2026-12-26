"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { KeyRound } from "lucide-react";
import { Alert, Button, ButtonLink, LoadingState, PasswordField } from "@/components/ui";
import { AuthLayout } from "@/components/auth/auth-layout";
import {
  EmailFlowError,
  emailFlowErrorMessage,
  markPasswordReset,
  resetPassword,
  takeTokenFromLocation,
} from "@/lib/auth/account-email";
import { useAuth } from "@/lib/auth/auth-context";
import { PASSWORD_MIN, resetPasswordErrors } from "@/lib/auth/validation";

interface Errors {
  password?: string;
  confirm?: string;
}

/**
 * Set a new password from the emailed link (SCRUM-563). The token is read once
 * and removed from the address bar. A reset ends every session on the server,
 * so this page doesn't need one and signs out the local one on success.
 */
export default function ResetPasswordPage() {
  const router = useRouter();
  const { status, signOut } = useAuth();
  // undefined: not read yet; null: the link had no token.
  const tokenRef = useRef<string | null | undefined>(undefined);
  const [linkState, setLinkState] = useState<"reading" | "ok" | "invalid">("reading");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [errors, setErrors] = useState<Errors>({});
  const [formError, setFormError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (tokenRef.current === undefined) tokenRef.current = takeTokenFromLocation(window.location, window.history);
    // The token is only in the address bar, which the server render can't read.
    setLinkState(tokenRef.current ? "ok" : "invalid");
  }, []);

  async function onSubmit(ev: React.FormEvent) {
    ev.preventDefault();
    setFormError(null);
    const e = resetPasswordErrors(password, confirm);
    setErrors(e);
    if (Object.keys(e).length || !tokenRef.current) return;

    setSubmitting(true);
    try {
      await resetPassword(tokenRef.current, password);
      tokenRef.current = null;
      // The server has ended every session, this one included.
      if (status === "authenticated") signOut();
      markPasswordReset();
      router.replace("/login");
    } catch (err) {
      // The form already checks the password, so a 422 means the token is bad.
      if (err instanceof EmailFlowError && (err.code === "invalid_token" || err.code === "invalid")) {
        tokenRef.current = null;
        setLinkState("invalid");
      } else {
        setFormError(emailFlowErrorMessage(err));
      }
      setSubmitting(false);
    }
  }

  return (
    <AuthLayout
      allowSignedIn
      title="تعيين كلمة مرور جديدة"
      description={
        linkState === "invalid"
          ? undefined
          : "اختر كلمة مرور جديدة لحسابك. سيُطلب منك تسجيل الدخول بها على كل أجهزتك."
      }
      footer={
        <Link href="/login" className="font-semibold text-primary hover:underline">
          العودة إلى تسجيل الدخول
        </Link>
      }
    >
      {linkState === "reading" ? (
        <LoadingState />
      ) : linkState === "invalid" ? (
        <div className="space-y-4">
          <Alert tone="danger" title="الرابط غير صالح">
            {emailFlowErrorMessage(new EmailFlowError("invalid_token"))}
          </Alert>
          <ButtonLink href="/forgot-password" size="lg" className="w-full">
            طلب رابط جديد
          </ButtonLink>
        </div>
      ) : (
        <form noValidate onSubmit={onSubmit} className="space-y-4">
          {formError ? <Alert tone="danger">{formError}</Alert> : null}
          <PasswordField
            label="كلمة المرور الجديدة"
            name="new-password"
            autoComplete="new-password"
            hint={`${PASSWORD_MIN} أحرف على الأقل، وتحتوي على حروف وأرقام.`}
            required
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            error={errors.password}
          />
          <PasswordField
            label="تأكيد كلمة المرور"
            name="confirm-password"
            autoComplete="new-password"
            required
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
            error={errors.confirm}
          />
          <Button
            type="submit"
            size="lg"
            className="w-full"
            loading={submitting}
            icon={<KeyRound aria-hidden className="size-5" />}
          >
            {submitting ? "جارٍ الحفظ…" : "حفظ كلمة المرور"}
          </Button>
        </form>
      )}
    </AuthLayout>
  );
}
