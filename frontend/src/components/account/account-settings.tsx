"use client";

/**
 * Account settings (SCRUM-566, story SCRUM-500, PRD C13): personal details,
 * password change, consent history and "delete my data".
 *
 * Every part loads and saves on its own, so a failure in one doesn't hide the
 * others. The browser checks the same rules as the API so mistakes show next
 * to the field, but the API has the final word.
 *
 * Email is read-only: the API can't change it until the change-email flow
 * with verification exists.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { FileCheck2, KeyRound, ShieldAlert, UserRound } from "lucide-react";
import { getCurrentToken, useAuth } from "@/lib/auth/auth-context";
import { isEgyptianMobile, passwordError } from "@/lib/auth/validation";
import {
  ACCOUNT_LIMITS,
  AccountApiError,
  DELETE_CONFIRM_WORD,
  accountErrorMessage,
  changePassword,
  deleteMyData,
  getAccount,
  getConsents,
  updateAccount,
  type Account,
  type AccountChanges,
  type ConsentRecord,
} from "@/lib/account/api";
import { LEGAL_DOC_TITLES, type LegalDoc } from "@/lib/legal/api";
import { formatDate, formatDateTime } from "@/lib/format";
import {
  Alert,
  Button,
  Card,
  CardBody,
  CardHeader,
  EmptyState,
  ErrorState,
  PageHeader,
  PasswordField,
  Skeleton,
  TextField,
} from "@/components/ui";

/** Length in characters as the API counts them (code points). */
const textLength = (value: string) => [...value].length;
const CONTROL_CHARS = /[\u0000-\u001f\u007f-\u009f]/;

/** "+201012345678" -> "01012345678", the way people write it in Egypt. */
function localPhone(phone: string | null): string {
  return phone ? phone.replace(/^\+20/, "0") : "";
}

/**
 * A session that ended (401) sends the user back to sign in. A 401 for a token
 * that was already replaced (a request sent just before a password change) is
 * ignored: the session now holds the new token.
 */
function useSignOutOnUnauthorized() {
  const { signOut } = useAuth();
  return useCallback(
    (err: unknown, usedToken: string | null) => {
      if (!(err instanceof AccountApiError) || err.code !== "unauthorized") return;
      if (usedToken === getCurrentToken()) signOut();
    },
    [signOut],
  );
}

export function AccountSettings() {
  return (
    <>
      <PageHeader title="إعدادات الحساب" description="بياناتك الشخصية، وكلمة المرور، وموافقاتك، وحذف بياناتك." />
      <div className="space-y-6">
        <PersonalDetails />
        <PasswordSection />
        <ConsentHistory />
        <DeleteData />
      </div>
    </>
  );
}

// --- personal details -------------------------------------------------------------

type DetailsState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "ready"; account: Account };

function PersonalDetails() {
  const { token, updateSession } = useAuth();
  const onAuthError = useSignOutOnUnauthorized();
  const [state, setState] = useState<DetailsState>({ status: "loading" });
  const [name, setName] = useState("");
  const [phone, setPhone] = useState("");
  const [showErrors, setShowErrors] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [savedNow, setSavedNow] = useState(false);

  // A token change (e.g. after a password change) must not reload and wipe edits.
  const tokenRef = useRef(token);
  useEffect(() => {
    tokenRef.current = token;
  }, [token]);

  const load = useCallback(async () => {
    setState({ status: "loading" });
    const used = tokenRef.current;
    try {
      const account = await getAccount(used);
      setState({ status: "ready", account });
      setName(account.fullName ?? "");
      setPhone(localPhone(account.phone));
    } catch (err) {
      onAuthError(err, used);
      setState({ status: "error", message: accountErrorMessage(err) });
    }
  }, [onAuthError]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  if (state.status === "loading") return <SectionSkeleton title="البيانات الشخصية" />;
  if (state.status === "error") {
    return (
      <Card>
        <CardHeader title="البيانات الشخصية" />
        <CardBody>
          <ErrorState title="تعذّر تحميل بياناتك" description={state.message} onRetry={() => void load()} />
        </CardBody>
      </Card>
    );
  }

  const saved = state.account;
  const trimmedName = name.trim();
  const trimmedPhone = phone.trim();
  const changes: AccountChanges = {};
  if (trimmedName !== (saved.fullName ?? "")) changes.fullName = trimmedName;
  if (trimmedPhone !== localPhone(saved.phone)) changes.phone = trimmedPhone || null;

  // Only what is sent is checked: an older value the rules now refuse (e.g. a
  // one-letter name from sign-up) must not block saving the other field.
  const errors: { name?: string; phone?: string } = {};
  if (changes.fullName !== undefined) {
    if (textLength(trimmedName) < ACCOUNT_LIMITS.nameMin) errors.name = "اكتب اسمك (حرفان على الأقل).";
    else if (textLength(trimmedName) > ACCOUNT_LIMITS.nameMax) errors.name = `الاسم أطول من ${ACCOUNT_LIMITS.nameMax} حرف.`;
    else if (CONTROL_CHARS.test(name)) errors.name = "الاسم يحتوي على رموز غير مسموحة.";
  }
  if (changes.phone && !isEgyptianMobile(trimmedPhone))
    errors.phone = "اكتب رقم موبايل مصري من 11 رقماً يبدأ بـ 010 أو 011 أو 012 أو 015.";
  const edited = name !== (saved.fullName ?? "") || phone !== localPhone(saved.phone);
  const shown = showErrors ? errors : {};

  const touch = () => {
    setSavedNow(false);
    setSaveError(null);
  };

  const onSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setShowErrors(true);
    if (errors.name || errors.phone) return;
    if (Object.keys(changes).length === 0) {
      // Only spaces changed: nothing to send.
      setName(saved.fullName ?? "");
      setPhone(localPhone(saved.phone));
      return;
    }
    setSaving(true);
    setSaveError(null);
    try {
      const account = await updateAccount(token, changes);
      setState({ status: "ready", account });
      setName(account.fullName ?? "");
      setPhone(localPhone(account.phone));
      setShowErrors(false);
      setSavedNow(true);
      // The name in the header and menu comes from the session.
      if (account.fullName) {
        const fullName = account.fullName;
        updateSession((s) => ({ ...s, user: { ...s.user, name: fullName } }));
      }
    } catch (err) {
      onAuthError(err, token);
      setSaveError(accountErrorMessage(err));
    } finally {
      setSaving(false);
    }
  };

  const onReset = () => {
    setName(saved.fullName ?? "");
    setPhone(localPhone(saved.phone));
    setShowErrors(false);
    touch();
  };

  return (
    <Card>
      <CardHeader
        title={<SectionTitle icon={<UserRound aria-hidden className="size-4" />}>البيانات الشخصية</SectionTitle>}
        description={`عضو منذ ${formatDate(saved.createdAt)}`}
      />
      <CardBody>
        <form onSubmit={onSubmit} noValidate>
          <fieldset disabled={saving} className="min-w-0 space-y-4">
            <div className="grid gap-4 sm:grid-cols-2">
              <TextField
                label="الاسم"
                required
                autoComplete="name"
                value={name}
                maxLength={ACCOUNT_LIMITS.nameMax}
                onChange={(e) => {
                  setName(e.target.value);
                  touch();
                }}
                error={shown.name}
              />
              <TextField
                label="رقم الموبايل"
                hint="اختياري. اتركه فارغاً لحذفه."
                type="tel"
                inputMode="tel"
                autoComplete="tel"
                dir="ltr"
                className="text-right"
                placeholder="01XXXXXXXXX"
                value={phone}
                onChange={(e) => {
                  setPhone(e.target.value);
                  touch();
                }}
                error={shown.phone}
              />
              <TextField
                label="البريد الإلكتروني"
                hint="لا يمكن تغيير البريد الإلكتروني من هنا حالياً."
                type="email"
                dir="ltr"
                className="text-right"
                value={saved.email}
                readOnly
                aria-readonly
              />
            </div>

            {saveError ? <Alert tone="danger" title="لم تُحفظ التغييرات">{saveError}</Alert> : null}
            {savedNow ? <Alert tone="success" title="تم حفظ بياناتك" /> : null}

            <div className="flex flex-wrap items-center gap-3">
              <Button type="submit" loading={saving} disabled={saving || !edited}>
                حفظ التغييرات
              </Button>
              <Button type="button" variant="secondary" onClick={onReset} disabled={saving || !edited}>
                تراجع
              </Button>
            </div>
          </fieldset>
        </form>
      </CardBody>
    </Card>
  );
}

// --- password ------------------------------------------------------------------

function PasswordSection() {
  const { token, updateSession } = useAuth();
  const onAuthError = useSignOutOnUnauthorized();
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [showErrors, setShowErrors] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState(false);

  const errors: { current?: string; next?: string; confirm?: string } = {};
  if (!current) errors.current = "أدخل كلمة المرور الحالية.";
  errors.next = passwordError(next);
  if (!errors.next && next.length > ACCOUNT_LIMITS.passwordMax)
    errors.next = `كلمة المرور أطول من ${ACCOUNT_LIMITS.passwordMax} حرفاً.`;
  if (!errors.next && current && next === current) errors.next = "كلمة المرور الجديدة يجب أن تختلف عن الحالية.";
  if (confirm !== next) errors.confirm = "كلمتا المرور غير متطابقتين.";
  const hasErrors = Boolean(errors.current || errors.next || errors.confirm);
  const shown = showErrors ? errors : {};

  const touch = () => {
    setError(null);
    setDone(false);
  };

  const onSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setShowErrors(true);
    if (hasErrors) return;
    setSaving(true);
    setError(null);
    try {
      const fresh = await changePassword(token, current, next);
      // Every older token stopped working: keep this session on the new one.
      updateSession((s) => ({ ...s, token: fresh.token, expiresAt: fresh.expiresAt }));
      setCurrent("");
      setNext("");
      setConfirm("");
      setShowErrors(false);
      setDone(true);
    } catch (err) {
      onAuthError(err, token);
      setError(accountErrorMessage(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card>
      <CardHeader
        title={<SectionTitle icon={<KeyRound aria-hidden className="size-4" />}>كلمة المرور</SectionTitle>}
        description="بعد التغيير يُسجَّل خروجك من أي جهاز آخر."
      />
      <CardBody>
        <form onSubmit={onSubmit} noValidate>
          <fieldset disabled={saving} className="min-w-0 space-y-4">
            <div className="grid gap-4 sm:grid-cols-2">
              <div className="sm:col-span-2 sm:max-w-[calc(50%-0.5rem)]">
                <PasswordField
                  label="كلمة المرور الحالية"
                  autoComplete="current-password"
                  maxLength={1024}
                  value={current}
                  onChange={(e) => {
                    setCurrent(e.target.value);
                    touch();
                  }}
                  error={shown.current}
                />
              </div>
              <PasswordField
                label="كلمة المرور الجديدة"
                hint={`${ACCOUNT_LIMITS.passwordMin} أحرف على الأقل، وتحتوي على حروف وأرقام.`}
                autoComplete="new-password"
                maxLength={ACCOUNT_LIMITS.passwordMax}
                value={next}
                onChange={(e) => {
                  setNext(e.target.value);
                  touch();
                }}
                error={shown.next}
              />
              <PasswordField
                label="تأكيد كلمة المرور الجديدة"
                autoComplete="new-password"
                maxLength={ACCOUNT_LIMITS.passwordMax}
                value={confirm}
                onChange={(e) => {
                  setConfirm(e.target.value);
                  touch();
                }}
                error={shown.confirm}
              />
            </div>

            {error ? <Alert tone="danger" title="لم تتغير كلمة المرور">{error}</Alert> : null}
            {done ? (
              <Alert tone="success" title="تم تغيير كلمة المرور">
                ستبقى مسجَّلاً على هذا الجهاز. استخدم كلمة المرور الجديدة عند الدخول من أي جهاز آخر.
              </Alert>
            ) : null}

            <Button type="submit" loading={saving} disabled={saving || !(current || next || confirm)}>
              تغيير كلمة المرور
            </Button>
          </fieldset>
        </form>
      </CardBody>
    </Card>
  );
}

// --- consent history -------------------------------------------------------------

type ConsentsState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "ready"; consents: ConsentRecord[] };

function consentTitle(type: string): string {
  return type in LEGAL_DOC_TITLES ? LEGAL_DOC_TITLES[type as LegalDoc] : type;
}

function ConsentHistory() {
  const { token } = useAuth();
  const onAuthError = useSignOutOnUnauthorized();
  const [state, setState] = useState<ConsentsState>({ status: "loading" });
  const tokenRef = useRef(token);
  useEffect(() => {
    tokenRef.current = token;
  }, [token]);

  const load = useCallback(async () => {
    setState({ status: "loading" });
    const used = tokenRef.current;
    try {
      setState({ status: "ready", consents: await getConsents(used) });
    } catch (err) {
      onAuthError(err, used);
      setState({ status: "error", message: accountErrorMessage(err) });
    }
  }, [onAuthError]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  if (state.status === "loading") return <SectionSkeleton title="سجل الموافقات" />;

  return (
    <Card>
      <CardHeader
        title={<SectionTitle icon={<FileCheck2 aria-hidden className="size-4" />}>سجل الموافقات</SectionTitle>}
        description="كل موافقة أعطيتها، ونسخة النص الذي وافقت عليه، ووقتها."
      />
      <CardBody>
        {state.status === "error" ? (
          <ErrorState title="تعذّر تحميل سجل الموافقات" description={state.message} onRetry={() => void load()} />
        ) : state.consents.length === 0 ? (
          <EmptyState title="لا توجد موافقات مسجّلة" description="ستظهر هنا موافقاتك على الشروط والخصوصية ومشاركة الملخص." />
        ) : (
          <ul className="divide-y divide-border">
            {state.consents.map((c) => (
              <li key={c.id} className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 py-3 first:pt-0 last:pb-0">
                <div className="min-w-0">
                  <p className="text-sm font-medium">{consentTitle(c.type)}</p>
                  <p className="text-xs text-muted">
                    النسخة <span dir="ltr" className="font-mono">{c.version}</span>
                    {c.type === "share_summary" ? " · لطلب أرسلته إلى محامٍ" : null}
                  </p>
                </div>
                <time dateTime={c.acceptedAt} className="shrink-0 text-xs text-muted">
                  {formatDateTime(c.acceptedAt)}
                </time>
              </li>
            ))}
          </ul>
        )}
      </CardBody>
    </Card>
  );
}

// --- delete my data ----------------------------------------------------------------

function DeleteData() {
  const { token, signOut } = useAuth();
  const router = useRouter();
  const onAuthError = useSignOutOnUnauthorized();
  const [open, setOpen] = useState(false);
  const [password, setPassword] = useState("");
  const [word, setWord] = useState("");
  const [showErrors, setShowErrors] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const errors: { password?: string; word?: string } = {};
  if (!password) errors.password = "أدخل كلمة المرور.";
  if (word.trim() !== DELETE_CONFIRM_WORD) errors.word = `اكتب كلمة «${DELETE_CONFIRM_WORD}» للتأكيد.`;
  const shown = showErrors ? errors : {};

  const cancel = () => {
    setOpen(false);
    setPassword("");
    setWord("");
    setShowErrors(false);
    setError(null);
  };

  const onSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setShowErrors(true);
    if (errors.password || errors.word) return;
    setDeleting(true);
    setError(null);
    try {
      await deleteMyData(token, password);
      // Every token of the account stopped working: leave the signed-in area.
      router.replace("/");
      signOut();
    } catch (err) {
      onAuthError(err, token);
      setError(accountErrorMessage(err));
      setDeleting(false);
    }
  };

  return (
    <Card className="border-danger/30">
      <CardHeader
        title={
          <SectionTitle icon={<ShieldAlert aria-hidden className="size-4 text-danger" />}>حذف بياناتي</SectionTitle>
        }
        description="حذف نهائي لا يمكن التراجع عنه."
      />
      <CardBody className="space-y-4">
        <div className="space-y-2 text-sm">
          <p>عند الحذف:</p>
          <ul className="list-disc space-y-1 ps-5 text-muted">
            <li>تُحذف محادثاتك وطلباتك والقضايا المفتوحة منها ومستنداتك ونصوص عقودك ومواعيدك.</li>
            <li>يُحذف اسمك ورقم موبايلك وبريدك الإلكتروني، ويُغلق حسابك فلا يمكنك الدخول به مرة أخرى.</li>
            <li>يُسجَّل خروجك من كل الأجهزة.</li>
            <li>يبقى سجل موافقاتك (نوع النص ونسخته ووقت الموافقة) دليلاً قانونياً، دون أي بيانات شخصية.</li>
          </ul>
        </div>

        {!open ? (
          <Button variant="danger" onClick={() => setOpen(true)}>
            حذف بياناتي
          </Button>
        ) : (
          <form onSubmit={onSubmit} noValidate>
            <fieldset disabled={deleting} className="min-w-0 space-y-4">
              <div className="grid gap-4 sm:grid-cols-2">
                <PasswordField
                  label="كلمة المرور"
                  autoComplete="current-password"
                  maxLength={1024}
                  value={password}
                  onChange={(e) => {
                    setPassword(e.target.value);
                    setError(null);
                  }}
                  error={shown.password}
                />
                <TextField
                  label={`اكتب «${DELETE_CONFIRM_WORD}» للتأكيد`}
                  autoComplete="off"
                  value={word}
                  onChange={(e) => {
                    setWord(e.target.value);
                    setError(null);
                  }}
                  error={shown.word}
                />
              </div>

              {error ? <Alert tone="danger" title="لم تُحذف بياناتك">{error}</Alert> : null}

              <div className="flex flex-wrap items-center gap-3">
                <Button type="submit" variant="danger" loading={deleting}>
                  حذف بياناتي نهائياً
                </Button>
                <Button type="button" variant="secondary" onClick={cancel} disabled={deleting}>
                  إلغاء
                </Button>
              </div>
            </fieldset>
          </form>
        )}
      </CardBody>
    </Card>
  );
}

// --- shared --------------------------------------------------------------------------

function SectionTitle({ icon, children }: { icon: React.ReactNode; children: React.ReactNode }) {
  return (
    <span className="inline-flex items-center gap-2">
      {icon}
      {children}
    </span>
  );
}

function SectionSkeleton({ title }: { title: string }) {
  return (
    <Card aria-busy>
      <CardHeader title={title} />
      <CardBody className="space-y-3">
        <Skeleton className="h-4 w-1/3" />
        <Skeleton className="h-10 w-full" />
        <Skeleton className="h-10 w-2/3" />
      </CardBody>
    </Card>
  );
}
