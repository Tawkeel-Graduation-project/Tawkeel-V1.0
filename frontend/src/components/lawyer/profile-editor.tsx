"use client";

/**
 * The lawyer's profile editor (SCRUM-351, PRD L2): name, niches from the
 * fixed list, fee range, city, years of experience and a short bio.
 *
 * The first save fills the empty profile created at sign-up; later saves edit
 * it. Only changed fields are sent. The browser checks the same limits as the
 * API so mistakes show next to the field, but the API has the final word.
 * `verified` is shown read-only: only an admin changes it.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { BadgeCheck, Clock } from "lucide-react";
import Link from "next/link";
import { useAuth } from "@/lib/auth/auth-context";
import { cn } from "@/lib/cn";
import {
  PROFILE_LIMITS,
  ProfileApiError,
  SELECTABLE_NICHES,
  getLawyerProfile,
  missingForVerification,
  profileErrorCopy,
  updateLawyerProfile,
  type LawyerProfile,
  type ProfileChanges,
} from "@/lib/lawyer/profile";
import { canEdit, getVerification } from "@/lib/lawyer/verification";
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
  TextArea,
  TextField,
} from "@/components/ui";

interface FormValues {
  fullName: string;
  niches: string[];
  city: string;
  feeMin: string;
  feeMax: string;
  yearsExperience: string;
  bio: string;
}

type FieldErrors = Partial<Record<keyof FormValues, string>>;

/** What this form edits; the bar card number is set on the verification screen. */
type EditorChanges = Required<Omit<ProfileChanges, "barCardNumber">>;

type LoadState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "ready"; profile: LawyerProfile };

/** Arabic-Indic and Persian digits to Western, so "٥٠٠" is read as 500. */
function westernDigits(value: string): string {
  return value
    .replace(/[٠-٩]/g, (d) => String(d.charCodeAt(0) - 0x0660))
    .replace(/[۰-۹]/g, (d) => String(d.charCodeAt(0) - 0x06f0));
}

/** Length in characters as the API counts them (code points, not UTF-16 units). */
const textLength = (value: string) => [...value].length;

// The API refuses control characters in one-line fields and NUL anywhere.
const CONTROL_CHARS = /[\u0000-\u001f\u007f-\u009f]/;
const NUL = "\u0000";

function toForm(p: LawyerProfile): FormValues {
  return {
    fullName: p.fullName ?? "",
    niches: [...p.niches],
    city: p.city ?? "",
    feeMin: p.feeMin?.toString() ?? "",
    feeMax: p.feeMax?.toString() ?? "",
    yearsExperience: p.yearsExperience?.toString() ?? "",
    bio: p.bio ?? "",
  };
}

function sameForm(a: FormValues, b: FormValues): boolean {
  return (
    a.fullName === b.fullName &&
    a.city === b.city &&
    a.feeMin === b.feeMin &&
    a.feeMax === b.feeMax &&
    a.yearsExperience === b.yearsExperience &&
    a.bio === b.bio &&
    a.niches.length === b.niches.length &&
    a.niches.every((n) => b.niches.includes(n))
  );
}

type Whole = { value: number | null } | "invalid" | "too_big";

/** A whole number in [0, max], or null when empty. */
function parseWhole(raw: string, max: number): Whole {
  const value = westernDigits(raw.trim());
  if (value === "") return { value: null };
  if (!/^\d+$/.test(value)) return "invalid";
  const n = Number(value);
  return n <= max ? { value: n } : "too_big";
}

const NOT_A_NUMBER = "اكتب مبلغاً بالأرقام فقط، بدون كسور أو فواصل.";
const TOO_BIG = "المبلغ أكبر من المسموح.";

/**
 * Field errors, and the values to send. The name and niches can't be cleared
 * (the API refuses), but a new, empty profile can still be saved one part at
 * a time: they are only checked once the lawyer has filled or changed them.
 */
function validate(v: FormValues, saved: LawyerProfile): { errors: FieldErrors; parsed: EditorChanges } {
  const errors: FieldErrors = {};
  const name = v.fullName.trim();
  if (name !== (saved.fullName ?? "").trim()) {
    if (textLength(name) < PROFILE_LIMITS.nameMin) errors.fullName = "اكتب اسمك كما يظهر للعملاء (حرفان على الأقل).";
    else if (textLength(name) > PROFILE_LIMITS.nameMax) errors.fullName = `الاسم أطول من ${PROFILE_LIMITS.nameMax} حرف.`;
    else if (CONTROL_CHARS.test(name)) errors.fullName = "الاسم يحتوي على رموز غير مسموحة.";
  }

  if (v.niches.length === 0 && saved.niches.length > 0) errors.niches = "اختر تخصصاً واحداً على الأقل.";
  else if (v.niches.length > PROFILE_LIMITS.nichesMax)
    errors.niches = `يمكنك اختيار ${PROFILE_LIMITS.nichesMax} تخصصات على الأكثر.`;

  const city = v.city.trim();
  if (textLength(city) > PROFILE_LIMITS.cityMax) errors.city = `اسم المدينة أطول من ${PROFILE_LIMITS.cityMax} حرف.`;
  else if (CONTROL_CHARS.test(city)) errors.city = "اسم المدينة يحتوي على رموز غير مسموحة.";

  const feeMin = parseWhole(v.feeMin, PROFILE_LIMITS.feeMax);
  const feeMax = parseWhole(v.feeMax, PROFILE_LIMITS.feeMax);
  if (typeof feeMin === "string") errors.feeMin = feeMin === "too_big" ? TOO_BIG : NOT_A_NUMBER;
  if (typeof feeMax === "string") errors.feeMax = feeMax === "too_big" ? TOO_BIG : NOT_A_NUMBER;
  const low = typeof feeMin === "object" ? feeMin.value : null;
  const high = typeof feeMax === "object" ? feeMax.value : null;
  if (low !== null && high !== null && low > high) errors.feeMax = "أعلى أتعاب يجب ألا تقل عن أقل أتعاب.";

  const years = parseWhole(v.yearsExperience, PROFILE_LIMITS.yearsMax);
  if (typeof years === "string") errors.yearsExperience = `اكتب عدد السنوات من 0 إلى ${PROFILE_LIMITS.yearsMax}.`;

  const bio = v.bio.trim();
  if (textLength(bio) > PROFILE_LIMITS.bioMax) errors.bio = `النبذة أطول من ${PROFILE_LIMITS.bioMax} حرف.`;
  else if (bio.includes(NUL)) errors.bio = "النبذة تحتوي على رموز غير مسموحة.";

  return {
    errors,
    parsed: {
      fullName: name,
      niches: v.niches,
      city: city || null,
      feeMin: low,
      feeMax: high,
      yearsExperience: typeof years === "object" ? years.value : null,
      bio: bio || null,
    },
  };
}

/** Only the fields that differ from the saved profile. */
function changesFrom(saved: LawyerProfile, next: EditorChanges): ProfileChanges {
  const changes: ProfileChanges = {};
  // An empty name can't be sent (the API refuses to clear it).
  if (next.fullName && next.fullName !== (saved.fullName ?? "")) changes.fullName = next.fullName;
  const sameNiches =
    next.niches.length === saved.niches.length && next.niches.every((n) => saved.niches.includes(n));
  if (!sameNiches) changes.niches = next.niches;
  if (next.city !== saved.city) changes.city = next.city;
  if (next.feeMin !== saved.feeMin) changes.feeMin = next.feeMin;
  if (next.feeMax !== saved.feeMax) changes.feeMax = next.feeMax;
  if (next.yearsExperience !== saved.yearsExperience) changes.yearsExperience = next.yearsExperience;
  if (next.bio !== saved.bio) changes.bio = next.bio;
  return changes;
}

export function LawyerProfileEditor() {
  const { token } = useAuth();
  const [state, setState] = useState<LoadState>({ status: "loading" });
  const [values, setValues] = useState<FormValues | null>(null);
  const [showErrors, setShowErrors] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [savedNow, setSavedNow] = useState(false);
  // The name can't change while the documents are under review or approved:
  // the admin checked the ID against it (the API answers 409).
  const [nameLocked, setNameLocked] = useState(false);

  // Read the token through a ref: a token refresh (e.g. a sign-in in another
  // tab) must not reload the profile and wipe unsaved edits.
  const tokenRef = useRef(token);
  useEffect(() => {
    tokenRef.current = token;
  }, [token]);

  const load = useCallback(async () => {
    setState({ status: "loading" });
    try {
      const [profile, verification] = await Promise.all([
        getLawyerProfile(tokenRef.current),
        // If the status can't be read, fall back to `verified` below.
        getVerification(tokenRef.current).catch(() => null),
      ]);
      setNameLocked(verification ? !canEdit(verification.status) : profile.verified);
      setState({ status: "ready", profile });
      setValues(toForm(profile));
    } catch (err) {
      const code = err instanceof ProfileApiError ? err.code : "unknown";
      setState({ status: "error", message: profileErrorCopy[code] });
    }
  }, []);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  const saved = state.status === "ready" ? state.profile : null;
  const check = useMemo(() => (values && saved ? validate(values, saved) : null), [values, saved]);
  const changes = useMemo(
    () => (saved && check ? changesFrom(saved, check.parsed) : {}),
    [saved, check],
  );
  // What was typed differs from the saved profile, even if it can't be sent
  // yet (e.g. "5,000"): Save stays on, so pressing it shows the field error.
  const edited = Boolean(values && saved && !sameForm(values, toForm(saved)));

  // Warn before a reload or closing the tab with unsaved changes. (Links
  // inside the app are not covered.)
  useEffect(() => {
    if (!edited) return;
    const warn = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [edited]);

  if (state.status === "loading" || (state.status === "ready" && !values)) {
    return <PageSkeleton rows={3} />;
  }
  if (state.status === "error") {
    return (
      <>
        <PageHeader title="ملفي المهني" />
        <ErrorState title="تعذّر تحميل ملفك" description={state.message} onRetry={() => void load()} />
      </>
    );
  }
  if (!values || !check || !saved) return null;

  const errors = showErrors ? check.errors : {};
  const hasErrors = Object.keys(check.errors).length > 0;
  const missing = [...missingForVerification(saved), ...(saved.barCardNumber?.trim() ? [] : ["رقم القيد"])];

  const set = <K extends keyof FormValues>(key: K, value: FormValues[K]) => {
    setValues((v) => (v ? { ...v, [key]: value } : v));
    setSavedNow(false);
    setSaveError(null);
  };

  const toggleNiche = (key: string) =>
    set("niches", values.niches.includes(key) ? values.niches.filter((n) => n !== key) : [...values.niches, key]);

  const onSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setShowErrors(true);
    if (hasErrors) return;
    if (Object.keys(changes).length === 0) {
      // Only spaces changed: nothing to send.
      setValues(toForm(saved));
      return;
    }
    setSaving(true);
    setSaveError(null);
    try {
      // Never send a locked name: the API would refuse the whole save.
      const profile = await updateLawyerProfile(token, nameLocked ? { ...changes, fullName: undefined } : changes);
      setState({ status: "ready", profile });
      setValues(toForm(profile));
      setShowErrors(false);
      setSavedNow(true);
    } catch (err) {
      const code = err instanceof ProfileApiError ? err.code : "unknown";
      setSaveError(profileErrorCopy[code]);
    } finally {
      setSaving(false);
    }
  };

  const onReset = () => {
    setValues(toForm(saved));
    setShowErrors(false);
    setSaveError(null);
    setSavedNow(false);
  };

  return (
    <>
      <PageHeader
        title="ملفي المهني"
        description="هذه البيانات تظهر للعملاء وتُستخدم لترشيحك للقضايا المناسبة لتخصصك وأتعابك."
      />

      <div className="space-y-6">
        {saved.verified ? (
          <Alert tone="success" title="ملفك موثَّق">
            يظهر ملفك للعملاء، وأي تعديل تحفظه يظهر فوراً في ترشيحات المحامين.
          </Alert>
        ) : (
          <Alert tone="warning" title="ملفك قيد المراجعة">
            {missing.length > 0
              ? `لن يظهر ملفك للعملاء قبل توثيقه. لا يمكن توثيقه قبل استكمال: ${missing.join("، ")}.`
              : "لن يظهر ملفك للعملاء قبل أن يوثّقه فريق توكيل."}{" "}
            <Link href="/lawyer/verification" className="font-medium underline underline-offset-2">
              رفع مستندات التوثيق ومتابعة حالته
            </Link>
          </Alert>
        )}

        <form onSubmit={onSubmit} noValidate>
          {/* Locked while saving, so nothing typed meanwhile is overwritten. */}
          <fieldset disabled={saving} className="min-w-0 space-y-6">
          <Card>
            <CardHeader
              title="البيانات الأساسية"
              action={
                saved.verified ? (
                  <Badge tone="success">
                    <BadgeCheck aria-hidden className="size-3.5" />
                    موثَّق
                  </Badge>
                ) : (
                  <Badge tone="warning">
                    <Clock aria-hidden className="size-3.5" />
                    قيد المراجعة
                  </Badge>
                )
              }
            />
            <CardBody className="grid gap-4 sm:grid-cols-2">
              <TextField
                label="الاسم كما يظهر للعملاء"
                required
                autoComplete="name"
                disabled={nameLocked}
                hint={nameLocked ? "لا يمكن تغيير الاسم أثناء مراجعة مستنداتك أو بعد توثيقها." : undefined}
                value={values.fullName}
                onChange={(e) => set("fullName", e.target.value)}
                maxLength={PROFILE_LIMITS.nameMax}
                error={errors.fullName}
              />
              <TextField
                label="المدينة"
                hint="المدينة التي تعمل بها أساساً."
                autoComplete="address-level2"
                value={values.city}
                onChange={(e) => set("city", e.target.value)}
                maxLength={PROFILE_LIMITS.cityMax}
                error={errors.city}
              />
              <TextField
                label="سنوات الخبرة"
                inputMode="numeric"
                dir="ltr"
                className="text-right"
                value={values.yearsExperience}
                onChange={(e) => set("yearsExperience", e.target.value)}
                error={errors.yearsExperience}
              />
            </CardBody>
          </Card>

          <Card>
            <CardHeader title="التخصصات" description="اختر المجالات التي تقبل فيها قضايا. تُرشَّح فقط للقضايا من هذه المجالات." />
            <CardBody>
              <fieldset aria-describedby={errors.niches ? "niches-error" : undefined}>
                <legend className="sr-only">التخصصات</legend>
                <div className="flex flex-wrap gap-2">
                  {SELECTABLE_NICHES.map(({ key, label }) => {
                    const checked = values.niches.includes(key);
                    return (
                      <label
                        key={key}
                        className={cn(
                          "inline-flex cursor-pointer select-none items-center gap-2 rounded-full border px-3 py-1.5 text-sm transition-colors",
                          "has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-ring/40",
                          checked
                            ? "border-primary bg-primary-soft text-primary"
                            : "border-border bg-surface text-foreground hover:bg-surface-muted",
                        )}
                      >
                        <input
                          type="checkbox"
                          className="size-4 accent-[var(--color-primary)]"
                          checked={checked}
                          onChange={() => toggleNiche(key)}
                        />
                        {label}
                      </label>
                    );
                  })}
                </div>
                {errors.niches ? (
                  <p id="niches-error" className="mt-2 text-xs text-danger">
                    {errors.niches}
                  </p>
                ) : null}
              </fieldset>
            </CardBody>
          </Card>

          <Card>
            <CardHeader title="الأتعاب" description="نطاق أتعابك بالجنيه المصري. يُقارَن أقل مبلغ بميزانية العميل عند الترشيح." />
            <CardBody className="grid gap-4 sm:grid-cols-2">
              <TextField
                label="أقل أتعاب (ج.م)"
                inputMode="numeric"
                dir="ltr"
                className="text-right"
                value={values.feeMin}
                onChange={(e) => set("feeMin", e.target.value)}
                error={errors.feeMin}
              />
              <TextField
                label="أعلى أتعاب (ج.م)"
                inputMode="numeric"
                dir="ltr"
                className="text-right"
                value={values.feeMax}
                onChange={(e) => set("feeMax", e.target.value)}
                error={errors.feeMax}
              />
            </CardBody>
          </Card>

          <Card>
            <CardHeader title="نبذة عنك" />
            <CardBody>
              <TextArea
                label="نبذة قصيرة"
                hint={`${textLength(values.bio.trim())} / ${PROFILE_LIMITS.bioMax} حرف. خبرتك ونوع القضايا التي تفضّلها.`}
                rows={5}
                value={values.bio}
                onChange={(e) => set("bio", e.target.value)}
                error={errors.bio}
              />
            </CardBody>
          </Card>

          {saveError ? <Alert tone="danger" title="لم يُحفظ ملفك">{saveError}</Alert> : null}
          {savedNow ? (
            <Alert tone="success" title="تم حفظ ملفك">
              {saved.verified
                ? "يظهر التعديل فوراً في ترشيحات المحامين للعملاء."
                : "سيظهر ملفك للعملاء بعد توثيقه من فريق توكيل."}
            </Alert>
          ) : null}

          <div className="flex flex-wrap items-center gap-3">
            <Button type="submit" loading={saving} disabled={saving || !edited}>
              حفظ التغييرات
            </Button>
            <Button type="button" variant="secondary" onClick={onReset} disabled={saving || !edited}>
              تراجع عن التغييرات
            </Button>
            {edited && !saving ? <p className="text-sm text-muted">لديك تغييرات غير محفوظة.</p> : null}
          </div>
          </fieldset>
        </form>
      </div>
    </>
  );
}
