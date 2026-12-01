"use client";

import { useEffect, useRef, useState } from "react";
import { Paperclip, Send, Square } from "lucide-react";
import type { ChatStatus } from "@/lib/chat/types";
import { Button, DirectionalIcon } from "@/components/ui";
import { cn } from "@/lib/cn";
import {
  ACCEPT_ATTRIBUTE,
  FILE_PROBLEM_COPY,
  MAX_ATTACHMENTS,
  checkFile,
} from "@/lib/documents/checks";
import { ChatAttachments, type ChatAttachment } from "./chat-attachments";

interface ChatInputProps {
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void;
  onStop: () => void;
  status: ChatStatus;
  placeholder?: string;
  disabled?: boolean;
}

const MAX_QUERY_LENGTH = 1000;

export function ChatInput({
  value,
  onChange,
  onSubmit,
  onStop,
  status,
  placeholder = "اكتب سؤالك القانوني هنا…",
  disabled = false,
}: ChatInputProps) {
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  // Attached documents (SCRUM-389). UI only for now: they are checked and can
  // be previewed, but are not sent until uploading exists (SCRUM-270).
  const [attachments, setAttachments] = useState<ChatAttachment[]>([]);
  const [fileError, setFileError] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);

  async function addFiles(files: FileList | File[]) {
    const list = Array.from(files);
    if (list.length === 0) return;
    const room = MAX_ATTACHMENTS - attachments.length;
    const accepted: ChatAttachment[] = [];
    let error: string | null = null;
    for (const file of list) {
      if (accepted.length >= room) {
        error = `تقدر ترفع ${MAX_ATTACHMENTS} مستندات بحد أقصى.`;
        break;
      }
      const problem = await checkFile(file);
      if (problem) {
        error = `«${file.name}»: ${FILE_PROBLEM_COPY[problem]}`;
        continue;
      }
      accepted.push({ id: crypto.randomUUID(), file });
    }
    if (accepted.length) setAttachments((prev) => [...prev, ...accepted]);
    setFileError(error);
  }

  const isBlocked = disabled || status === "loading";

  // Ready to type: focus the box on mount and whenever it is enabled again
  // (e.g. after the reply arrives), so the client never has to click it.
  useEffect(() => {
    if (!isBlocked) textareaRef.current?.focus({ preventScroll: true });
  }, [isBlocked]);

  // Typing anywhere on the page goes into the box, unless another field,
  // a dialog or a shortcut (Ctrl/Cmd/Alt) has the keystroke.
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      const el = textareaRef.current;
      if (!el || el.disabled || e.defaultPrevented) return;
      if (e.ctrlKey || e.metaKey || e.altKey || e.isComposing || e.key.length !== 1) return;
      const active = document.activeElement as HTMLElement | null;
      if (
        active &&
        active !== document.body &&
        (active.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(active.tagName))
      ) {
        return;
      }
      if (document.querySelector('[role="dialog"], [role="alertdialog"], dialog[open]')) return;
      el.focus({ preventScroll: true });
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, []);

  // Auto-resize textarea as text grows
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    const nextHeight = Math.min(el.scrollHeight, 160);
    el.style.height = `${nextHeight}px`;
  }, [value]);

  const isTooLong = value.length > MAX_QUERY_LENGTH;
  const isStreaming = status === "streaming";
  const isLoading = status === "loading";
  const canSubmit = Boolean(value.trim()) && !isTooLong && !isStreaming && !isLoading && !disabled;

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (canSubmit) {
        onSubmit();
      }
    }
  }

  return (
    <div className="w-full">
      <div
        onDragOver={(e) => {
          if (!e.dataTransfer.types.includes("Files")) return;
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={(e) => {
          if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDragging(false);
        }}
        onDrop={(e) => {
          if (!e.dataTransfer.files.length) return;
          e.preventDefault();
          setDragging(false);
          void addFiles(e.dataTransfer.files);
        }}
        className={cn(
          "relative rounded-2xl border bg-surface shadow-md transition-all focus-within:ring-2",
          isTooLong
            ? "border-danger focus-within:border-danger focus-within:ring-danger/20"
            : "border-border focus-within:border-primary/50 focus-within:ring-primary/20",
          dragging && "border-primary border-dashed ring-2 ring-primary/20",
        )}
      >
        <ChatAttachments
          attachments={attachments}
          onRemove={(id) => {
            setAttachments((prev) => prev.filter((a) => a.id !== id));
            setFileError(null);
          }}
        />
        <textarea
          ref={textareaRef}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder={placeholder}
          disabled={disabled || isLoading}
          rows={1}
          className={cn(
            "w-full resize-none bg-transparent px-4 py-3 text-sm leading-relaxed text-foreground placeholder:text-muted/70 focus:outline-none",
            "min-h-[50px] max-h-[160px]",
          )}
        />

        <div className="flex items-center justify-between border-t border-border/40 px-3 py-2 bg-surface-muted/30 rounded-b-2xl">
          <div className="flex items-center">
            <input
              ref={fileInputRef}
              type="file"
              accept={ACCEPT_ATTRIBUTE}
              multiple
              hidden
              onChange={(e) => {
                if (e.target.files) void addFiles(e.target.files);
                e.target.value = "";
              }}
            />
            <button
              type="button"
              onClick={() => fileInputRef.current?.click()}
              disabled={disabled || attachments.length >= MAX_ATTACHMENTS}
              title="إرفاق مستند (PDF أو Word أو نص، حتى 10 ميجا)"
              className={cn(
                "inline-flex h-8 items-center gap-1.5 rounded-lg px-2.5 text-xs font-medium text-muted transition",
                "hover:bg-surface hover:text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-ring/40",
                "disabled:cursor-not-allowed disabled:opacity-50",
              )}
            >
              <Paperclip aria-hidden className="size-4" />
              إرفاق مستند
            </button>
          </div>

          <div className="flex items-center gap-2.5">
            {value.length > 500 ? (
              <span
                className={cn(
                  "text-[10px] font-mono",
                  isTooLong ? "font-bold text-danger" : "text-muted",
                )}
              >
                {value.length} / {MAX_QUERY_LENGTH}
              </span>
            ) : null}

            {isStreaming ? (
              <Button
                size="sm"
                variant="danger"
                onClick={onStop}
                icon={<Square aria-hidden className="size-3.5 fill-current" />}
                className="h-8 px-3 text-xs"
              >
                إيقاف التوليد
              </Button>
            ) : (
              <Button
                size="sm"
                variant="primary"
                onClick={onSubmit}
                disabled={!canSubmit}
                loading={isLoading}
                icon={
                  <DirectionalIcon>
                    <Send aria-hidden className="size-3.5" />
                  </DirectionalIcon>
                }
                className="h-8 px-3.5 text-xs font-semibold"
              >
                إرسال
              </Button>
            )}
          </div>
        </div>
      </div>

      {fileError ? (
        <p role="alert" className="mt-1 text-xs text-danger text-start">
          {fileError}
        </p>
      ) : attachments.length > 0 ? (
        <p className="mt-1 text-xs text-muted text-start">
          المساعد لسه مش بيقرا المستندات، فالإجابة هتكون من سؤالك بس. قريباً هتقدر تبعتها مع طلب المحامي.
        </p>
      ) : null}

      {isTooLong ? (
        <p className="mt-1 text-xs text-danger text-start">
          تجاوز السؤال الحد الأقصى المسموح ({MAX_QUERY_LENGTH} حرف). يرجى تقليص السؤال لضمان جودة الاسترجاع.
        </p>
      ) : (
        <p className="mt-1.5 text-center text-[11px] text-muted">
          المساعد الذكي للاسترشاد فقط ويستند إلى التشريعات المصرية. تحقق دائماً من دقة المواد القانونية.
        </p>
      )}
    </div>
  );
}
