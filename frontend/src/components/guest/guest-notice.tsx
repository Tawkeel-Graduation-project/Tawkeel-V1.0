"use client";

import { useState } from "react";
import { ShieldCheck } from "lucide-react";
import { Alert, Button, Card, CardBody, CardHeader } from "@/components/ui";
import { LegalTextView, useLegalText } from "@/components/legal/legal-text";
import { acceptGuestNotice, GuestError } from "@/lib/guest/session";

/**
 * SCRUM-539: the guest notice, accepted once per guest session before the
 * first question (story SCRUM-489). The full text from the server, an
 * unticked box, and the version that was shown is the one accepted. The
 * backend refuses guest questions until then (403 notice_required).
 */
export function GuestNotice({
  token,
  onAccepted,
  onSessionInvalid,
}: {
  token: string;
  onAccepted: () => void;
  onSessionInvalid: () => void;
}) {
  const { state, reload } = useLegalText("guest_notice");
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const text = state.status === "success" ? state.text : null;

  async function accept() {
    if (!text) return;
    setBusy(true);
    setError(null);
    try {
      await acceptGuestNotice(token, text.version);
      onAccepted();
    } catch (err) {
      const code = err instanceof GuestError ? err.code : "unknown";
      if (code === "stale_version") {
        setChecked(false);
        setError("تم تحديث الإشعار للتو. اقرأ النسخة الجديدة ووافق عليها.");
        void reload();
      } else if (code === "session_invalid") {
        onSessionInvalid();
      } else {
        setError(
          code === "network"
            ? "تعذّر الاتصال بالخادم. تحقّق من اتصالك وحاول مرة أخرى."
            : "تعذّر حفظ موافقتك. حاول مرة أخرى.",
        );
      }
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card className="mx-auto w-full max-w-2xl">
      <CardHeader
        title={
          <span className="inline-flex items-center gap-2">
            <ShieldCheck aria-hidden className="size-4 text-vivid" />
            قبل سؤالك الأول
          </span>
        }
        description="اقرأ إشعار الاستخدام ثم وافق عليه. تحتاج إلى الموافقة مرة واحدة في كل جلسة."
      />
      <CardBody className="space-y-4">
        <section aria-labelledby="guest-notice-title" className="space-y-3">
          <h2 id="guest-notice-title" className="sr-only">
            إشعار استخدام المساعد القانوني للزوار
          </h2>
          <div className="max-h-80 overflow-y-auto rounded-xl border border-border bg-surface-muted/40 p-4">
            {text ? (
              <LegalTextView markdown={text.text} />
            ) : state.status === "loading" ? (
              <p className="text-sm text-muted">جارٍ تحميل النص…</p>
            ) : (
              <p className="text-sm text-danger">
                تعذّر تحميل النص.{" "}
                <button
                  type="button"
                  className="font-semibold underline underline-offset-2"
                  onClick={() => void reload()}
                >
                  إعادة المحاولة
                </button>
              </p>
            )}
          </div>
          <label className="flex cursor-pointer items-start gap-2.5 text-sm">
            <input
              type="checkbox"
              checked={checked}
              disabled={!text || busy}
              onChange={(e) => setChecked(e.target.checked)}
              className="mt-0.5 size-4 shrink-0 accent-primary"
            />
            <span>قرأت إشعار الاستخدام وأوافق عليه.</span>
          </label>
        </section>

        {error ? <Alert tone="danger">{error}</Alert> : null}

        <div className="flex justify-end border-t border-border pt-4">
          <Button
            onClick={() => void accept()}
            loading={busy}
            disabled={!text || !checked}
            icon={<ShieldCheck aria-hidden className="size-4" />}
          >
            موافقة وبدء المحادثة
          </Button>
        </div>
      </CardBody>
    </Card>
  );
}
