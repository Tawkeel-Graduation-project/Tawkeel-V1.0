"use client";

import { useState } from "react";
import Link from "next/link";
import { Mail } from "lucide-react";
import { Alert, Button, TextField } from "@/components/ui";
import { AuthLayout } from "@/components/auth/auth-layout";
import { EMAIL_SENT_MESSAGE, emailFlowErrorMessage, forgotPassword } from "@/lib/auth/account-email";
import { isEmail } from "@/lib/auth/validation";

/**
 * Ask for a password reset link (SCRUM-563). The answer is the same whether or
 * not the email has an account (SCRUM-499).
 */
export default function ForgotPasswordPage() {
  const [email, setEmail] = useState("");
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
      await forgotPassword(value);
      setSent(true);
    } catch (err) {
      setFormError(emailFlowErrorMessage(err));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <AuthLayout
      title="نسيت كلمة المرور"
      description="أدخل بريدك الإلكتروني وسنرسل إليك رابطًا لتعيين كلمة مرور جديدة."
      footer={
        <Link href="/login" className="font-semibold text-primary hover:underline">
          العودة إلى تسجيل الدخول
        </Link>
      }
    >
      {sent ? (
        <Alert tone="success" title="تحقّق من بريدك">
          {EMAIL_SENT_MESSAGE}
        </Alert>
      ) : (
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
            className="w-full"
            loading={submitting}
            icon={<Mail aria-hidden className="size-5" />}
          >
            {submitting ? "جارٍ الإرسال…" : "إرسال رابط التعيين"}
          </Button>
        </form>
      )}
    </AuthLayout>
  );
}
