import { cn } from "@/lib/cn";

/**
 * Page intro for role home pages: a small label, the title, one line of
 * context and the main actions. Deliberately plain (no banner, gradient or
 * glow) so the page content, not decoration, carries the screen.
 */
export function Hero({
  eyebrow,
  title,
  description,
  actions,
  className,
}: {
  eyebrow?: string;
  title: string;
  description?: string;
  actions?: React.ReactNode;
  className?: string;
}) {
  return (
    <section className={cn("mb-8 max-w-2xl", className)}>
      {eyebrow ? <p className="mb-1 text-sm font-medium text-primary">{eyebrow}</p> : null}
      <h1 className="text-2xl font-bold sm:text-3xl">{title}</h1>
      {description ? <p className="mt-2 text-muted">{description}</p> : null}
      {actions ? <div className="mt-5 flex flex-wrap gap-3">{actions}</div> : null}
    </section>
  );
}
