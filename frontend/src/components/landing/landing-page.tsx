/**
 * Public landing page (the site root for signed-out visitors).
 *
 * Built to the installed design skills: a mostly neutral page with teal as the
 * single accent, flat colour and type, real product UI instead of stock art,
 * one idea per section, and no gradients, glows or icon tiles.
 *
 * Copy rule (context.md §4, §19): only claim what the product does today, and
 * never show legal text or sources as if they were real advice. The hero shows
 * a request summary (fields from lib/intake/fields.ts), not a legal answer.
 */
import Link from "next/link";
import { BookOpenCheck, Check, FileCheck2, History, Inbox, MessagesSquare, ShieldCheck, UserCheck } from "lucide-react";
import { ButtonLink } from "@/components/ui";
import { Brand } from "@/components/shell/brand";
import { FIELD_LABELS, NICHE_LABELS, URGENCY_LABELS } from "@/lib/intake/fields";

const wrap = "mx-auto w-full max-w-6xl px-4 sm:px-6 lg:px-8";

export function LandingPage() {
  return (
    <div className="min-h-screen bg-surface">
      <a
        href="#main"
        className="sr-only focus:not-sr-only focus:fixed focus:start-4 focus:top-4 focus:z-50 focus:rounded-lg focus:bg-surface focus:px-4 focus:py-2 focus:shadow"
      >
        تخطَّ إلى المحتوى
      </a>
      <SiteHeader />
      <main id="main">
        <HeroSection />
        <HowItWorks />
        <ForLawyers />
        <Principles />
        <Questions />
        <Closing />
      </main>
      <SiteFooter />
    </div>
  );
}

function SiteHeader() {
  return (
    <header className="sticky top-0 z-20 border-b border-border bg-surface/95 backdrop-blur">
      <div className={`${wrap} flex h-16 items-center gap-6`}>
        <Link href="/" aria-label="توكيل، الصفحة الرئيسية">
          <Brand />
        </Link>
        <nav aria-label="أقسام الصفحة" className="hidden items-center gap-6 text-sm text-muted md:flex">
          <a href="#how" className="hover:text-foreground">
            كيف يعمل
          </a>
          <a href="#lawyers" className="hover:text-foreground">
            للمحامين
          </a>
          <a href="#questions" className="hover:text-foreground">
            أسئلة شائعة
          </a>
        </nav>
        <div className="ms-auto flex items-center gap-2">
          <ButtonLink href="/login" variant="ghost" size="sm">
            تسجيل الدخول
          </ButtonLink>
          <ButtonLink href="/register" size="sm">
            إنشاء حساب
          </ButtonLink>
        </div>
      </div>
    </header>
  );
}

function HeroSection() {
  return (
    <section className={`${wrap} grid items-center gap-12 py-16 lg:grid-cols-[1.1fr_1fr] lg:py-24`}>
      <div>
        <h1 className="text-4xl leading-tight font-bold sm:text-5xl">
          من سؤالك القانوني
          <br />
          إلى المحامي المناسب.
        </h1>
        <p className="mt-5 max-w-xl text-lg text-muted">
          توكيل مساعد قانوني للقانون المصري. اسأل عن حقوقك بالعامية أو الفصحى، وحين تحتاج محاميًا يرتّب لك
          مشكلتك في ملخص واضح يصل إلى محامٍ متخصص بعد موافقتك.
        </p>
        <div className="mt-8 flex flex-wrap gap-3">
          <ButtonLink href="/register" size="lg" icon={<MessagesSquare aria-hidden className="size-5" />}>
            اسأل سؤالك الأول
          </ButtonLink>
          <ButtonLink href="/register?role=lawyer" size="lg" variant="secondary">
            انضم كمحامٍ
          </ButtonLink>
        </div>
        <p className="mt-8 flex items-center gap-2 text-sm text-muted">
          <BookOpenCheck aria-hidden className="size-4 shrink-0 text-primary" />
          كل إجابة تذكر مصدرها من القانون، أو تقول بوضوح إنه لا يوجد مصدر.
        </p>
      </div>
      <RequestPreview />
    </section>
  );
}

/** Illustration of what a lawyer receives. Static markup, not a working form. */
function RequestPreview() {
  const rows: { label: string; value: string | null }[] = [
    { label: FIELD_LABELS.niche, value: NICHE_LABELS.labor },
    {
      label: FIELD_LABELS.facts,
      value: "فصلني صاحب العمل دون إنذار بعد أربع سنوات في الشركة، ولم أستلم مستحقاتي.",
    },
    { label: FIELD_LABELS.parties, value: "العامل وصاحب العمل" },
    { label: FIELD_LABELS.urgency, value: URGENCY_LABELS.soon },
    { label: FIELD_LABELS.documents, value: null },
  ];

  return (
    <figure aria-label="مثال على ملخص طلب كما يصل إلى المحامي" className="w-full">
      <div className="rounded-2xl border border-border bg-surface">
        <div className="flex items-center justify-between gap-3 border-b border-border px-5 py-4">
          <p className="flex items-center gap-2 font-semibold">
            <Inbox aria-hidden className="size-4 text-primary" />
            طلب جديد
          </p>
          <span className="rounded-full bg-primary-soft px-2.5 py-0.5 text-xs font-medium text-primary">
            وافق العميل على الملخص
          </span>
        </div>
        <dl className="divide-y divide-border">
          {rows.map(({ label, value }) => (
            <div key={label} className="grid grid-cols-[7.5rem_1fr] gap-3 px-5 py-3 text-sm">
              <dt className="text-muted">{label}</dt>
              <dd className={value ? "" : "text-muted"}>{value ?? "لم يُذكر"}</dd>
            </div>
          ))}
        </dl>
        <div aria-hidden className="flex gap-2 border-t border-border px-5 py-4">
          <span className="inline-flex h-9 items-center rounded-lg bg-primary px-4 text-sm font-medium text-primary-foreground">
            قبول الطلب
          </span>
          <span className="inline-flex h-9 items-center rounded-lg border border-border px-4 text-sm font-medium">
            اعتذار
          </span>
        </div>
      </div>
      <figcaption className="mt-3 text-xs text-muted">مثال توضيحي لملخص طلب كما يراه المحامي.</figcaption>
    </figure>
  );
}

const steps = [
  {
    title: "اسأل عن مشكلتك",
    text: "اكتب سؤالك كما تقوله. المساعد يجيب من نصوص القانون المصري ويذكر المادة التي استند إليها.",
  },
  {
    title: "راجع ملخص قضيتك",
    text: "إذا احتجت محاميًا، يسألك المساعد أسئلة قليلة ويكتب ملخصًا. تعدّله وتوافق عليه قبل أن يُرسل.",
  },
  {
    title: "اختر محاميًا",
    text: "نقترح محامين في تخصص مشكلتك. ترسل الطلب، وتتابع ردّ المحامي من صفحة طلباتك.",
  },
];

function HowItWorks() {
  return (
    <section id="how" className="scroll-mt-16 border-t border-border bg-background py-20 lg:py-24">
      <div className={wrap}>
        <h2 className="max-w-2xl text-3xl font-bold">ثلاث خطوات من السؤال إلى المحامي</h2>
        <ol className="mt-12 grid gap-10 md:grid-cols-3">
          {steps.map(({ title, text }, i) => (
            <li key={title}>
              <span className="text-sm font-semibold text-primary tabular-nums">
                {(i + 1).toLocaleString("ar-EG")}
              </span>
              <h3 className="mt-2 text-xl font-semibold">{title}</h3>
              <p className="mt-2 text-muted">{text}</p>
            </li>
          ))}
        </ol>
      </div>
    </section>
  );
}

const lawyerPoints = [
  { icon: Inbox, text: "طلبات تصلك بملخص منظّم: ماذا حدث، الأطراف، التواريخ، والمعلومات الناقصة." },
  { icon: UserCheck, text: "تقبل الطلب أو تعتذر عنه، ويصل ردّك إلى العميل مباشرة." },
  { icon: FileCheck2, text: "عند القبول يُفتح ملف قضية تلقائيًا، فيه الملخص وبيانات التواصل وملاحظاتك الخاصة." },
  { icon: History, text: "سجل نشاط لكل طلب وقضية يوضّح ما حدث ومتى." },
];

function ForLawyers() {
  return (
    <section id="lawyers" className="scroll-mt-16 bg-primary py-20 text-primary-foreground lg:py-24">
      <div className={`${wrap} grid gap-12 lg:grid-cols-2`}>
        <div>
          <p className="text-sm font-medium text-primary-foreground/75">للمحامين</p>
          <h2 className="mt-2 text-3xl leading-snug font-bold">
            ابدأ الاستشارة وأنت تعرف القضية،
            <br />
            لا من ورقة فارغة.
          </h2>
          <p className="mt-4 max-w-md text-primary-foreground/80">
            توكيل يجمع المعلومات قبل أن يصلك الطلب، ولا يتخذ أي خطوة باسمك. ما يقترحه الذكاء الاصطناعي يبقى مسودة
            حتى توافق عليه.
          </p>
          {/* Inverse button: the shared variants assume a light ground, so this one is spelled out. */}
          <Link
            href="/register?role=lawyer"
            className="mt-8 inline-flex h-12 items-center rounded-lg bg-primary-foreground px-6 font-medium text-primary transition hover:bg-primary-foreground/90"
          >
            أنشئ حساب محامٍ
          </Link>
        </div>
        <ul className="space-y-6 lg:pt-8">
          {lawyerPoints.map(({ icon: Icon, text }) => (
            <li key={text} className="flex items-start gap-4">
              <Icon aria-hidden className="mt-1 size-5 shrink-0 text-primary-foreground/80" />
              <span className="text-lg">{text}</span>
            </li>
          ))}
        </ul>
      </div>
    </section>
  );
}

const principles = [
  {
    icon: BookOpenCheck,
    title: "المصدر قبل الإجابة",
    text: "كل إجابة قانونية تذكر النص الذي استندت إليه. وإذا لم نجد مصدرًا نقول ذلك، ولا نخمّن.",
  },
  {
    icon: ShieldCheck,
    title: "لا شيء يُرسل دون موافقتك",
    text: "ملخص مشكلتك لا يصل إلى أي محامٍ قبل أن تراجعه وتوافق عليه.",
  },
  {
    icon: Check,
    title: "مساعد، لا بديل عن المحامي",
    text: "المعلومات للاسترشاد. القرار في قضيتك يبقى لك ولمحاميك.",
  },
];

function Principles() {
  return (
    <section className="py-20 lg:py-24">
      <div className={wrap}>
        <h2 className="max-w-2xl text-3xl font-bold">ما نلتزم به</h2>
        <div className="mt-12 grid gap-10 md:grid-cols-3">
          {principles.map(({ icon: Icon, title, text }) => (
            <div key={title}>
              <h3 className="flex items-center gap-2 text-xl font-semibold">
                <Icon aria-hidden className="size-5 shrink-0 text-primary" />
                {title}
              </h3>
              <p className="mt-2 text-muted">{text}</p>
            </div>
          ))}
        </div>
      </div>
    </section>
  );
}

const questions = [
  {
    q: "هل يغني توكيل عن استشارة محامٍ؟",
    a: "لا. المساعد يشرح لك القانون ويذكر مصادره لتفهم موقفك، لكنه لا يقدّم استشارة قانونية رسمية. للقرار في قضيتك تحتاج محاميًا، ولهذا نساعدك على الوصول إليه.",
  },
  {
    q: "من يرى ملخص مشكلتي؟",
    a: "لا أحد قبل موافقتك. بعد أن تراجع الملخص وتوافق عليه، يصل فقط إلى المحامي الذي اخترت أن ترسل إليه الطلب.",
  },
  {
    q: "على أي قانون تعتمد الإجابات؟",
    a: "على التشريعات المصرية. وتظهر مع كل إجابة المادة التي استندت إليها، فتستطيع فتحها وقراءة نصها.",
  },
  {
    q: "هل أستطيع الكتابة بالعامية؟",
    a: "نعم. اكتب سؤالك كما تقوله، بالعامية المصرية أو بالفصحى.",
  },
];

function Questions() {
  return (
    <section id="questions" className="scroll-mt-16 border-t border-border bg-background py-20 lg:py-24">
      <div className={`${wrap} grid gap-10 lg:grid-cols-[1fr_2fr]`}>
        <h2 className="text-3xl font-bold">أسئلة شائعة</h2>
        <div className="divide-y divide-border border-y border-border">
          {questions.map(({ q, a }) => (
            <details key={q} className="group py-5">
              <summary className="flex cursor-pointer list-none items-center justify-between gap-4 text-lg font-semibold [&::-webkit-details-marker]:hidden">
                {q}
                <span aria-hidden className="text-2xl leading-none text-muted transition-transform group-open:rotate-45">
                  +
                </span>
              </summary>
              <p className="mt-3 text-muted">{a}</p>
            </details>
          ))}
        </div>
      </div>
    </section>
  );
}

function Closing() {
  return (
    <section className="py-20 lg:py-24">
      <div className={`${wrap} flex flex-col items-start gap-6 md:flex-row md:items-center md:justify-between`}>
        <div>
          <h2 className="text-3xl font-bold">ابدأ بسؤال واحد.</h2>
          <p className="mt-2 text-muted">بعد إنشاء الحساب تستطيع أن تسأل المساعد مباشرة.</p>
        </div>
        <div className="flex flex-wrap gap-3">
          <ButtonLink href="/register" size="lg">
            إنشاء حساب
          </ButtonLink>
          <ButtonLink href="/login" size="lg" variant="secondary">
            تسجيل الدخول
          </ButtonLink>
        </div>
      </div>
    </section>
  );
}

function SiteFooter() {
  return (
    <footer className="border-t border-border bg-background">
      <div className={`${wrap} flex flex-col gap-4 py-10 text-sm text-muted md:flex-row md:items-center md:justify-between`}>
        <Brand subtitle="مساعدك القانوني الذكي" />
        <p className="max-w-md">
          المعلومات التي يقدّمها توكيل للاسترشاد فقط، ولا تُعد استشارة قانونية رسمية أو بديلًا عن محامٍ مختص.
        </p>
      </div>
    </footer>
  );
}
