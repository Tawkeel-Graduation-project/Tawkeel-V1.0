"use client";

import { FileText, X } from "lucide-react";
import { formatFileSize, kindOf } from "@/lib/documents/checks";
import { cn } from "@/lib/cn";

export interface ChatAttachment {
  id: string;
  file: File;
}

const KIND_LABEL = { pdf: "PDF", docx: "Word", txt: "نص" } as const;

/**
 * The documents the client attached (SCRUM-389). PDF and text files open in a
 * new tab for a preview; Word files can't be shown by the browser.
 */
export function ChatAttachments({
  attachments,
  onRemove,
}: {
  attachments: ChatAttachment[];
  onRemove: (id: string) => void;
}) {
  if (attachments.length === 0) return null;

  function preview(file: File) {
    const url = URL.createObjectURL(file);
    window.open(url, "_blank", "noopener,noreferrer");
    window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
  }

  return (
    <div className="flex flex-wrap gap-2 px-3 pt-3">
      {attachments.map(({ id, file }) => {
        const kind = kindOf(file.name);
        const canPreview = kind === "pdf" || kind === "txt";
        return (
          <div
            key={id}
            className="flex max-w-full items-center gap-2 rounded-xl border border-border bg-surface-muted/50 py-1.5 ps-2.5 pe-1.5 text-xs"
          >
            <FileText aria-hidden className="size-4 shrink-0 text-primary" />
            <button
              type="button"
              onClick={() => canPreview && preview(file)}
              disabled={!canPreview}
              title={canPreview ? "معاينة المستند" : file.name}
              className={cn(
                "min-w-0 text-start",
                canPreview && "hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-ring/40 rounded",
              )}
            >
              <span className="block max-w-48 truncate font-medium text-foreground" dir="auto">
                {file.name}
              </span>
              <span className="block text-[10px] text-muted">
                {kind ? KIND_LABEL[kind] : ""} · {formatFileSize(file.size)}
              </span>
            </button>
            <button
              type="button"
              onClick={() => onRemove(id)}
              aria-label={`إزالة ${file.name}`}
              className="rounded-md p-1 text-muted transition hover:bg-surface hover:text-danger focus:outline-none focus-visible:ring-2 focus-visible:ring-ring/40"
            >
              <X aria-hidden className="size-3.5" />
            </button>
          </div>
        );
      })}
    </div>
  );
}
