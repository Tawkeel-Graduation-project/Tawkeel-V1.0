"use client";

import { useCallback, useEffect, useState } from "react";
import { ShieldCheck } from "lucide-react";
import { Alert, Button, Card, CardBody, CardHeader, LoadingState } from "@/components/ui";
import { useAuth } from "@/lib/auth/auth-context";
import {
  acceptConsent,
  CONSENT_REQUIRED_EVENT,
  getMissingConsents,
  LegalError,
  LEGAL_DOC_TITLES,
  type AccountDoc,
  type LegalText,
} from "@/lib/legal/api";
import { LegalTextView, useLegalText } from "./legal-text";

type GateState = { status: "checking" } | { status: "ok" } | { status: "missing"; docs: AccountDoc[] };

const ACCOUNT_DOCS: AccountDoc[] = ["terms", "privacy"];

/**
 * SCRUM-559 (C13): the app can't be used without the current terms and
 * privacy consents. Accounts made before consents existed, or users who
 * accepted an older version, see this screen until they accept. The backend
 * enforces it too (403 consent_required on every client / lawyer route);
 * this only asks the user.
 *
 * Once the page has been shown it stays mounted (hidden) while the consent
 * screen is up, so a version change mid-session doesn't lose unsaved edits.
 */
export function ConsentGate({ children }: { children: React.ReactNode }) {
  const { token } = useAuth();
  const [state, setState] = useState<GateState>({ status: "checking" });
  /** The page has been shown once: keep it mounted from then on. */
  const [unlocked, setUnlocked] = useState(false);

  const check = useCallback(
    async (fromBackend: boolean) => {
      try {
        const docs = await getMissingConsents(token);
        if (docs.length) setState({ status: "missing", docs });
        else {
          setState({ status: "ok" });
          setUnlocked(true);
        }
      } catch {
        if (fromBackend) {
          // The backend said a consent is missing but we can't ask which:
          // ask for both (accepting one already accepted is harmless).
          setState({ status: "missing", docs: ACCOUNT_DOCS });
        } else {
          // Network or session problems are shown by the page itself.
          setState({ status: "ok" });
          setUnlocked(true);
        }
      }
    },
    [token],
  );

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void check(false);
    // A version changed while the app was open: an API call got 403 consent_required.
    const onRequired = () => void check(true);
    window.addEventListener(CONSENT_REQUIRED_EVENT, onRequired);
    return () => window.removeEventListener(CONSENT_REQUIRED_EVENT, onRequired);
  }, [check]);

  const missing = state.status === "missing";
  return (
    <>
      {state.status === "checking" ? <LoadingState label="جارٍ التحميل…" className="py-16" /> : null}
      {missing ? (
        <ConsentScreen key={state.docs.join(",")} docs={state.docs} onAccepted={() => void check(false)} />
      ) : null}
      {unlocked ? (
        <div hidden={missing} inert={missing}>
          {children}
        </div>
      ) : null}
    </>
  );
}

function ConsentScreen({ docs, onAccepted }: { docs: AccountDoc[]; onAccepted: () => void }) {
  const { token, signOut } = useAuth();
  /** The version each document was shown at, once its text has loaded. */
  const [versions, setVersions] = useState<Partial<Record<AccountDoc, string>>>({});
  const [accepted, setAccepted] = useState<Partial<Record<AccountDoc, boolean>>>({});
  /** Bumped after a stale_version so every text loads again. */
  const [round, setRound] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const ready = docs.every((d) => versions[d]);
  const allTicked = docs.every((d) => accepted[d]);

  const onLoaded = useCallback((doc: AccountDoc, text: LegalText | null) => {
    setVersions((v) => ({ ...v, [doc]: text?.version }));
  }, []);

  async function accept() {
    setBusy(true);
    setError(null);
    try {
      for (const doc of docs) await acceptConsent(doc, versions[doc]!, token);
      onAccepted();
    } catch (err) {
      const code = err instanceof LegalError ? err.code : "unknown";
      if (code === "stale_version") {
        setAccepted({});
        setVersions({});
        setRound((r) => r + 1);
        setError("تم تحديث النص للتو. اقرأ النسخة الجديدة ووافق عليها مرة أخرى.");
      } else if (code === "unauthorized") {
        signOut();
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
    <Card className="mx-auto max-w-2xl">
      <CardHeader
        title={
          <span className="inline-flex items-center gap-2">
            <ShieldCheck aria-hidden className="size-4 text-vivid" />
            وافق على الشروط للمتابعة
          </span>
        }
        description="لا يمكن استخدام توكيل قبل الموافقة على النسخة الحالية من النصوص التالية. اقرأ كل نص ثم وافق عليه."
      />
      <CardBody className="space-y-5">
        {docs.map((doc) => (
          <ConsentDoc
            key={`${doc}-${round}`}
            doc={doc}
            checked={Boolean(accepted[doc])}
            disabled={busy}
            onCheck={(v) => setAccepted((a) => ({ ...a, [doc]: v }))}
            onLoaded={onLoaded}
          />
        ))}

        {error ? <Alert tone="danger">{error}</Alert> : null}

        <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4">
          <Button variant="ghost" onClick={signOut} disabled={busy}>
            تسجيل الخروج
          </Button>
          <Button
            onClick={() => void accept()}
            loading={busy}
            disabled={!ready || !allTicked}
            icon={<ShieldCheck aria-hidden className="size-4" />}
          >
            موافقة ومتابعة
          </Button>
        </div>
      </CardBody>
    </Card>
  );
}

/** One document: its full text and its own unticked box. Loads only this text. */
function ConsentDoc({
  doc,
  checked,
  disabled,
  onCheck,
  onLoaded,
}: {
  doc: AccountDoc;
  checked: boolean;
  disabled: boolean;
  onCheck: (v: boolean) => void;
  onLoaded: (doc: AccountDoc, text: LegalText | null) => void;
}) {
  const { state, reload } = useLegalText(doc);
  const text = state.status === "success" ? state.text : null;

  useEffect(() => {
    onLoaded(doc, text);
  }, [doc, text, onLoaded]);

  return (
    <section aria-labelledby={`consent-${doc}`} className="space-y-3">
      <h2 id={`consent-${doc}`} className="font-semibold">
        {LEGAL_DOC_TITLES[doc]}
      </h2>
      <div className="max-h-80 overflow-y-auto rounded-xl border border-border bg-surface-muted/40 p-4">
        {text ? (
          <LegalTextView markdown={text.text} />
        ) : state.status === "loading" ? (
          <p className="text-sm text-muted">جارٍ تحميل النص…</p>
        ) : (
          <p className="text-sm text-danger">
            تعذّر تحميل النص.{" "}
            <button type="button" className="font-semibold underline underline-offset-2" onClick={() => void reload()}>
              إعادة المحاولة
            </button>
          </p>
        )}
      </div>
      <label className="flex cursor-pointer items-start gap-2.5 text-sm">
        <input
          type="checkbox"
          checked={checked}
          disabled={!text || disabled}
          onChange={(e) => onCheck(e.target.checked)}
          className="mt-0.5 size-4 shrink-0 accent-primary"
        />
        <span>
          {doc === "terms"
            ? "قرأت شروط الاستخدام وأوافق عليها."
            : "أوافق على معالجة بياناتي كما هو موضّح في إشعار الخصوصية."}
        </span>
      </label>
    </section>
  );
}
