/**
 * Client-side checks for uploaded documents (SCRUM-389).
 *
 * Same rules as the backend's services/security/documents.py (SCRUM-391), so
 * the client hears about a wrong file right away: PDF, Word (.docx) or plain
 * text, at most 10 MB, and the content must really be that kind of file.
 * The backend checks again when uploading is connected (SCRUM-270).
 */

import { formatNumber } from "@/lib/format";

export const ALLOWED_EXTENSIONS = [".pdf", ".docx", ".txt"] as const;
export const MAX_FILE_BYTES = 10 * 1024 * 1024;
export const MAX_ATTACHMENTS = 5;
export const ACCEPT_ATTRIBUTE = ALLOWED_EXTENSIONS.join(",");

export type DocumentKind = "pdf" | "docx" | "txt";

export type FileProblem = "type" | "size" | "empty" | "content" | "name";

export const FILE_PROBLEM_COPY: Record<FileProblem, string> = {
  type: "نقبل ملفات PDF أو Word (docx) أو نص (txt) بس.",
  size: "الملف أكبر من 10 ميجا.",
  empty: "الملف فاضي.",
  content: "محتوى الملف مش مطابق لنوعه. جرّب تحفظه تاني وترفعه.",
  name: "اسم الملف فيه رموز مش مسموحة.",
};

export function extensionOf(name: string): string {
  const dot = name.lastIndexOf(".");
  return dot >= 0 ? name.slice(dot).toLowerCase() : "";
}

export function kindOf(name: string): DocumentKind | null {
  const ext = extensionOf(name);
  return ext === ".pdf" ? "pdf" : ext === ".docx" ? "docx" : ext === ".txt" ? "txt" : null;
}

function startsWith(bytes: Uint8Array, signature: number[]): boolean {
  return signature.every((b, i) => bytes[i] === b);
}

/** Checks a file's name, type, size and first bytes; null when it is fine. */
export async function checkFile(file: File): Promise<FileProblem | null> {
  if (!file.name || /[\\/\0]|\.\./.test(file.name)) return "name";
  const kind = kindOf(file.name);
  if (!kind) return "type";
  if (file.size === 0) return "empty";
  if (file.size > MAX_FILE_BYTES) return "size";
  if (kind === "txt") {
    try {
      new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer());
      return null;
    } catch {
      return "content";
    }
  }
  const head = new Uint8Array(await file.slice(0, 5).arrayBuffer());
  if (kind === "pdf" && !startsWith(head, [0x25, 0x50, 0x44, 0x46, 0x2d])) return "content"; // %PDF-
  if (kind === "docx" && !startsWith(head, [0x50, 0x4b, 0x03, 0x04])) return "content"; // PK zip
  return null;
}

/** "320 ك.ب" / "2.4 م.ب" */
export function formatFileSize(bytes: number): string {
  if (bytes < 1024 * 1024) return `${formatNumber(Math.max(1, Math.round(bytes / 1024)))} ك.ب`;
  return `${formatNumber(bytes / (1024 * 1024), { maximumFractionDigits: 1 })} م.ب`;
}
