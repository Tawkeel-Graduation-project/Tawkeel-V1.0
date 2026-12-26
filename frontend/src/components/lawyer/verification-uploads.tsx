"use client";

/**
 * The lawyer's identity verification screen (SCRUM-546, story SCRUM-494):
 * upload the bar card, both sides of the national ID and a selfie holding the
 * ID, add the bar card number, then send everything to the admin review queue.
 *
 * Shows where the review stands: not sent, under review, verified, or rejected
 * with the reason and note the admin gave (and when the kept images will be
 * deleted). Uploads and the bar card number are locked while the review is
 * pending or approved; the API enforces the same rule. The lawyer never sees
 * the images again after uploading: the API only says which ones are on file.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { BadgeCheck, Clock, FileUp, Send } from "lucide-react";
import { useAuth } from "@/lib/auth/auth-context";
import { formatDate, formatDateTime } from "@/lib/format";
import {
  PROFILE_LIMITS,
  ProfileApiError,
  getLawyerProfile,
  profileErrorCopy,
  updateLawyerProfile,
  type LawyerProfile,
} from "@/lib/lawyer/profile";
import {
  ACCEPTED_TYPES,
  DOC_COPY,
  DOC_KINDS,
  PROFILE_PAGE_FIELDS,
  REJECTION_COPY,
  canEdit,
  checkFile,
  fileProblemCopy,
  getVerification,
  missingForSubmit,
  missingLabels,
  submitVerification,
  uploadVerificationDocument,
  verificationErrorMessage,
  VerificationApiError,
  type DocKind,
  type VerificationState,
} from "@/lib/lawyer/verification";
import {
  Alert,
  Badge,
  Button,
  Card,
  CardBody,
  CardHeader,
  ErrorState,
  PageHeader,
  PageSkeleton,
  TextField,
} from "@/components/ui";

type LoadState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "ready"; verification: VerificationState; profile: LawyerProfile };

const TITLE = "التحقق من الهوية";
// The API refuses control characters in one-line fields.
const CONTROL_CHARS = /[\u0000-\u001f\u007f-\u009f]/;

function loadError(err: unknown): string {
  if (err instanceof ProfileApiError) return profileErrorCopy[err.code];
  return verificationErrorMessage(err);
}

function StatusAlert({ v }: { v: VerificationState }) {
  if (v.status === "approved") {
    return (
      <Alert tone="success" title="تم توثيق هويتك">
        يظهر ملفك للعملاء بعلامة «موثَّق». حُذفت صور مستنداتك بعد التوثيق.
      </Alert>
    );
  }
  if (v.status === "pending") {
    return (
      <Alert tone="info" title="مستنداتك قيد المراجعة">
        {v.submittedAt ? `أُرسلت في ${formatDateTime(v.submittedAt)}. ` : ""}
        سيراجعها فريق توكيل ويُبلغك بالنتيجة هنا. لا يمكن تغيير المستندات أو الاسم أو رقم القيد أثناء المراجعة.
      </Alert>
    );
  }
  if (v.status === "rejected") {
    const anyOnFile = DOC_KINDS.some((k) => v.documents[k]);
    return (
      <Alert tone="danger" title="لم يُقبل طلب التوثيق">
        <p>{v.rejectionReason ? REJECTION_COPY[v.rejectionReason] : REJECTION_COPY.other}</p>
        {v.rejectionNote ? (
          <p className="mt-2">
            <span className="font-medium">ملاحظة فريق المراجعة: </span>
            {/* The admin's own words, shown as plain text. */}
            <span className="whitespace-pre-line">{v.rejectionNote}</span>
          </p>
        ) : null}
        <p className="mt-2">
          {anyOnFile && v.documentsExpireAt
            ? `استبدل ما يلزم ثم أرسل الطلب مرة أخرى قبل ${formatDate(v.documentsExpireAt)}. بعد هذا التاريخ تُحذف المستندات المرفوعة وتحتاج إلى رفعها كلها من جديد.`
            : anyOnFile
              ? "استبدل ما يلزم ثم أرسل الطلب مرة أخرى."
              : "حُذفت المستندات السابقة. ارفع المستندات الأربعة من جديد ثم أرسل الطلب."}
        </p>
      </Alert>
    );
  }
  return (
    <Alert tone="warning" title="هويتك غير موثَّقة بعد">
      لن يظهر ملفك للعملاء قبل التوثيق. ارفع المستندات الأربعة وأضف رقم القيد، ثم أرسلها للمراجعة.
    </Alert>
  );
}

export function LawyerVerificationUploads() {
  const { token } = useAuth();
  const [state, setState] = useState<LoadState>({ status: "loading" });
  const [barCard, setBarCard] = useState("");
  const [barCardError, setBarCardError] = useState<string | null>(null);
  const [savingBarCard, setSavingBarCard] = useState(false);
  const [barCardSaved, setBarCardSaved] = useState(false);
  const [uploading, setUploading] = useState<DocKind | null>(null);
  const [docErrors, setDocErrors] = useState<Partial<Record<DocKind, string>>>({});
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const inputs = useRef<Partial<Record<DocKind, HTMLInputElement | null>>>({});

  // Read the token through a ref: a token refresh must not reload the page
  // and wipe a typed bar card number.
  const tokenRef = useRef(token);
  useEffect(() => {
    tokenRef.current = token;
  }, [token]);

  const load = useCallback(async () => {
    setState({ status: "loading" });
    try {
      const [verification, profile] = await Promise.all([
        getVerification(tokenRef.current),
        getLawyerProfile(tokenRef.current),
      ]);
      setState({ status: "ready", verification, profile });
      setBarCard(profile.barCardNumber ?? "");
    } catch (err) {
      setState({ status: "error", message: loadError(err) });
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  /**
   * After a 409 the screen is out of date (e.g. the images were deleted after
   * a rejection, or the review moved on in another tab): reload it quietly
   * and keep the error message on screen.
   */
  const resyncAfter = async (err: unknown) => {
    if (!(err instanceof VerificationApiError) || !["locked", "incomplete"].includes(err.code)) return;
    try {
      const [verification, profile] = await Promise.all([
        getVerification(tokenRef.current),
        getLawyerProfile(tokenRef.current),
      ]);
      setState({ status: "ready", verification, profile });
    } catch {
      // Keep what is shown; the error message already tells the lawyer to refresh.
    }
  };

  if (state.status === "loading") return <PageSkeleton rows={3} />;
  if (state.status === "error") {
    return (
      <>
        <PageHeader title={TITLE} />
        <ErrorState title="تعذّر تحميل حالة التوثيق" description={state.message} onRetry={() => void load()} />
      </>
    );
  }

  const { verification: v, profile } = state;
  const editable = canEdit(v.status);
  const busy = uploading !== null || submitting || savingBarCard;
  const missing = missingForSubmit(v.documents, profile);
  const missingOnProfilePage = missing.filter((m) => (PROFILE_PAGE_FIELDS as readonly string[]).includes(m));
  const barCardEdited = barCard.trim() !== (profile.barCardNumber ?? "");

  const onPick = async (kind: DocKind, file: File | undefined) => {
    if (!file) return;
    setSubmitError(null);
    const problem = checkFile(file);
    if (problem) {
      setDocErrors((e) => ({ ...e, [kind]: fileProblemCopy[problem] }));
      return;
    }
    setDocErrors((e) => ({ ...e, [kind]: undefined }));
    setUploading(kind);
    try {
      const verification = await uploadVerificationDocument(token, kind, file);
      setState({ status: "ready", verification, profile });
    } catch (err) {
      setDocErrors((e) => ({ ...e, [kind]: verificationErrorMessage(err) }));
      await resyncAfter(err);
    } finally {
      setUploading(null);
    }
  };

  const onSaveBarCard = async (e: React.FormEvent) => {
    e.preventDefault();
    const value = barCard.trim();
    if (!value) return setBarCardError("اكتب رقم القيد كما هو مكتوب على كارنيه النقابة.");
    if ([...value].length > PROFILE_LIMITS.barCardMax)
      return setBarCardError(`رقم القيد أطول من ${PROFILE_LIMITS.barCardMax} حرفاً.`);
    if (CONTROL_CHARS.test(value)) return setBarCardError("رقم القيد يحتوي على رموز غير مسموحة.");
    setBarCardError(null);
    setSavingBarCard(true);
    try {
      const saved = await updateLawyerProfile(token, { barCardNumber: value });
      setState({ status: "ready", verification: v, profile: saved });
      setBarCard(saved.barCardNumber ?? "");
      setBarCardSaved(true);
    } catch (err) {
      setBarCardError(loadError(err));
    } finally {
      setSavingBarCard(false);
    }
  };

  const onSubmit = async () => {
    setSubmitting(true);
    setSubmitError(null);
    try {
      const verification = await submitVerification(token);
      setState({ status: "ready", verification, profile });
      setDocErrors({});
    } catch (err) {
      setSubmitError(verificationErrorMessage(err));
      await resyncAfter(err);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <>
      <PageHeader
        title={TITLE}
        description="يراجع فريق توكيل كارنيه النقابة والبطاقة الشخصية قبل أن يظهر ملفك للعملاء."
      />

      <div className="space-y-6">
        <StatusAlert v={v} />

        <Card>
          <CardHeader title="رقم القيد بالنقابة" description="يطابقه فريق المراجعة مع كارنيه النقابة." />
          <CardBody>
            <form onSubmit={onSaveBarCard} noValidate className="flex flex-col gap-3 sm:flex-row sm:items-start">
              <div className="min-w-0 flex-1">
                <TextField
                  label="رقم القيد"
                  dir="ltr"
                  className="text-right"
                  autoComplete="off"
                  value={barCard}
                  maxLength={PROFILE_LIMITS.barCardMax}
                  disabled={!editable || savingBarCard}
                  onChange={(e) => {
                    setBarCard(e.target.value);
                    setBarCardError(null);
                    setBarCardSaved(false);
                  }}
                  error={barCardError ?? undefined}
                  hint={barCardSaved ? "تم حفظ رقم القيد." : undefined}
                />
              </div>
              {editable ? (
                <Button
                  type="submit"
                  variant="secondary"
                  className="sm:mt-6"
                  loading={savingBarCard}
                  disabled={busy || !barCardEdited}
                >
                  حفظ الرقم
                </Button>
              ) : null}
            </form>
          </CardBody>
        </Card>

        <Card>
          <CardHeader
            title="المستندات"
            description="صورة JPEG أو PNG أو ملف PDF، حتى 5 ميجابايت لكل مستند. تأكد أن الكتابة واضحة وأن الصورة كاملة."
          />
          <CardBody>
            <ul className="divide-y divide-border">
              {DOC_KINDS.map((kind) => {
                const onFile = v.documents[kind];
                const error = docErrors[kind];
                const { title, hint } = DOC_COPY[kind];
                return (
                  <li key={kind} className="flex flex-col gap-3 py-4 first:pt-0 last:pb-0 sm:flex-row sm:items-center">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <p className="font-medium text-foreground">{title}</p>
                        {onFile ? (
                          <Badge tone="success">
                            <BadgeCheck aria-hidden className="size-3.5" />
                            مرفوع
                          </Badge>
                        ) : (
                          <Badge tone="neutral">غير مرفوع</Badge>
                        )}
                      </div>
                      <p className="mt-1 text-sm text-muted">{hint}</p>
                      {error ? (
                        <p id={`${kind}-error`} role="alert" className="mt-1 text-sm text-danger">
                          {error}
                        </p>
                      ) : null}
                    </div>
                    {editable ? (
                      <>
                        <input
                          ref={(el) => {
                            inputs.current[kind] = el;
                          }}
                          type="file"
                          accept={ACCEPTED_TYPES.join(",")}
                          className="sr-only"
                          tabIndex={-1}
                          aria-hidden
                          onChange={(e) => {
                            const file = e.target.files?.[0];
                            // Clear it, so picking the same file again still fires.
                            e.target.value = "";
                            void onPick(kind, file);
                          }}
                        />
                        <Button
                          type="button"
                          variant="secondary"
                          icon={<FileUp aria-hidden className="size-4" />}
                          loading={uploading === kind}
                          disabled={busy}
                          aria-describedby={error ? `${kind}-error` : undefined}
                          aria-label={`${onFile ? "استبدال" : "رفع"} ${title}`}
                          onClick={() => inputs.current[kind]?.click()}
                        >
                          {uploading === kind ? "جارٍ الرفع…" : onFile ? "استبدال" : "رفع ملف"}
                        </Button>
                      </>
                    ) : null}
                  </li>
                );
              })}
            </ul>
          </CardBody>
        </Card>

        <p className="text-sm text-muted">
          تُحفظ المستندات مشفّرة ولا يطّلع عليها إلا فريق المراجعة في توكيل، ولا يمكن تنزيلها من حسابك. تُحذف بعد
          توثيق هويتك، أو بعد مدة قصيرة من رفض الطلب إن لم تُرسله مرة أخرى.
        </p>

        {editable ? (
          <div className="space-y-3">
            {missingOnProfilePage.length > 0 ? (
              <Alert tone="warning" title="ملفك المهني غير مكتمل">
                أكمل {missingLabels(missingOnProfilePage).join("، ")} في{" "}
                <Link href="/lawyer/profile" className="font-medium underline underline-offset-2">
                  ملفك المهني
                </Link>{" "}
                قبل الإرسال.
              </Alert>
            ) : null}
            {submitError ? <Alert tone="danger" title="لم يُرسل الطلب">{submitError}</Alert> : null}
            <div className="flex flex-wrap items-center gap-3">
              <Button
                type="button"
                icon={<Send aria-hidden className="size-4" />}
                loading={submitting}
                disabled={busy || missing.length > 0 || barCardEdited}
                onClick={() => void onSubmit()}
              >
                {v.status === "rejected" ? "إعادة الإرسال للمراجعة" : "إرسال للمراجعة"}
              </Button>
              {barCardEdited ? (
                <p className="text-sm text-muted">احفظ رقم القيد أولاً.</p>
              ) : missing.length > 0 ? (
                <p className="text-sm text-muted">ينقص: {missingLabels(missing).join("، ")}.</p>
              ) : (
                <p className="text-sm text-muted">لن تتمكن من تغيير المستندات أثناء المراجعة.</p>
              )}
            </div>
          </div>
        ) : v.status === "pending" ? (
          <p className="flex items-center gap-2 text-sm text-muted">
            <Clock aria-hidden className="size-4" />
            ننتظر قرار فريق المراجعة.
          </p>
        ) : null}
      </div>
    </>
  );
}
