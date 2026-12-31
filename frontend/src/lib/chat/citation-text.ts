import type { Citation } from "./types";

/** What «نسخ نص المادة» copies: the law's words in quotes, our notes after them. */
export function citationCopyText(citation: Citation): string {
  const title = citation.title ? `${citation.title}\n` : "";
  const parts = [`${citation.sourceName} - ${citation.articleNumber ?? ""}\n${title}`];
  if (citation.text) parts.push(`"${citation.text}"`);
  if (citation.notes?.length) {
    parts.push(["", "ملاحظات توكيل (ليست من نص القانون):", ...citation.notes].join("\n"));
  }
  return parts.join("\n");
}
