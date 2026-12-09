"use client";

import { Fragment, useCallback, useEffect, useState } from "react";
import { ChevronDown } from "lucide-react";
import { getLegalText, LEGAL_DOC_TITLES, type LegalDoc, type LegalText } from "@/lib/legal/api";
import { cn } from "@/lib/cn";

export type LegalTextState =
  | { status: "loading" }
  | { status: "error" }
  | { status: "success"; text: LegalText };

/**
 * Loads the current version of a legal text; `reload` after a stale_version.
 * With `enabled` false nothing is fetched (e.g. once the consent is given).
 */
export function useLegalText(doc: LegalDoc, enabled = true) {
  const [state, setState] = useState<LegalTextState>({ status: "loading" });

  const reload = useCallback(async () => {
    setState({ status: "loading" });
    try {
      setState({ status: "success", text: await getLegalText(doc) });
    } catch {
      setState({ status: "error" });
    }
  }, [doc]);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    if (enabled) void reload();
  }, [reload, enabled]);

  return { state, reload };
}

/**
 * The legal text, collapsed under its title so the form stays short. Native
 * <details>, so it opens with the keyboard and screen readers without extra code.
 */
export function LegalTextDetails({ doc, state, className }: { doc: LegalDoc; state: LegalTextState; className?: string }) {
  return (
    <details className={cn("group rounded-lg border border-border bg-surface", className)}>
      <summary className="flex cursor-pointer list-none items-center justify-between gap-2 px-3 py-2 text-xs font-semibold text-primary [&::-webkit-details-marker]:hidden">
        قراءة {LEGAL_DOC_TITLES[doc]}
        <ChevronDown aria-hidden className="size-3.5 transition group-open:rotate-180" />
      </summary>
      <div className="max-h-72 overflow-y-auto border-t border-border px-3 py-3">
        {state.status === "success" ? (
          <LegalTextView markdown={state.text.text} />
        ) : state.status === "loading" ? (
          <p className="text-xs text-muted">جارٍ تحميل النص…</p>
        ) : (
          <p className="text-xs text-danger">تعذّر تحميل النص.</p>
        )}
      </div>
    </details>
  );
}

type Block =
  | { kind: "heading"; level: number; text: string }
  | { kind: "quote"; text: string }
  | { kind: "list"; items: string[] }
  | { kind: "paragraph"; text: string };

/** The small Markdown subset the legal texts use: headings, lists, quotes, bold. */
export function parseLegalMarkdown(markdown: string): Block[] {
  const blocks: Block[] = [];
  for (const raw of markdown.split("\n")) {
    const line = raw.trim();
    const last = blocks.at(-1);
    if (!line) continue;
    const heading = /^(#{1,3})\s+(.*)$/.exec(line);
    if (heading) {
      blocks.push({ kind: "heading", level: heading[1].length, text: heading[2] });
    } else if (line.startsWith("- ")) {
      if (last?.kind === "list") last.items.push(line.slice(2));
      else blocks.push({ kind: "list", items: [line.slice(2)] });
    } else if (line.startsWith(">")) {
      blocks.push({ kind: "quote", text: line.replace(/^>\s*/, "") });
    } else {
      blocks.push({ kind: "paragraph", text: line });
    }
  }
  return blocks;
}

/** Text with **bold** spans. Rendered as React text, never as HTML. */
function Inline({ text }: { text: string }) {
  return (
    <>
      {text.split(/(\*\*[^*]+\*\*)/).map((part, i) =>
        part.startsWith("**") && part.endsWith("**") && part.length > 4 ? (
          <strong key={i} className="font-semibold text-foreground">
            {part.slice(2, -2)}
          </strong>
        ) : (
          <Fragment key={i}>{part}</Fragment>
        ),
      )}
    </>
  );
}

export function LegalTextView({ markdown }: { markdown: string }) {
  return (
    <div className="space-y-2 text-sm leading-relaxed text-muted">
      {parseLegalMarkdown(markdown).map((block, i) => {
        switch (block.kind) {
          case "heading":
            return block.level === 1 ? (
              <h3 key={i} className="text-base font-bold text-foreground">
                <Inline text={block.text} />
              </h3>
            ) : (
              <h4 key={i} className="pt-1 font-semibold text-foreground">
                <Inline text={block.text} />
              </h4>
            );
          case "quote":
            return (
              <p key={i} className="rounded-md border-s-4 border-warning bg-warning-soft px-3 py-2 text-xs">
                <Inline text={block.text} />
              </p>
            );
          case "list":
            return (
              <ul key={i} className="list-disc space-y-1 ps-5">
                {block.items.map((item, j) => (
                  <li key={j}>
                    <Inline text={item} />
                  </li>
                ))}
              </ul>
            );
          default:
            return (
              <p key={i}>
                <Inline text={block.text} />
              </p>
            );
        }
      })}
    </div>
  );
}
