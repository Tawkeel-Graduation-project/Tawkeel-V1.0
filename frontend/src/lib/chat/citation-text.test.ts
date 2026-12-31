/** SCRUM-510: our notes on an article never read as the law's own words. */
import { describe, expect, it } from "vitest";
import { toAssistantFields } from "./api";
import { citationCopyText } from "./citation-text";
import type { Citation } from "./types";

const citation: Citation = {
  id: "S1",
  sourceType: "تشريع مصري",
  sourceName: "القانون رقم 25 لسنة 1920",
  articleNumber: "المادة 3",
  text: "نص المادة",
};

describe("citationCopyText", () => {
  it("quotes the law text only and lists the notes after it", () => {
    const copied = citationCopyText({ ...citation, notes: ["قضت المحكمة بعدم الدستورية."] });
    expect(copied).toContain('"نص المادة"');
    expect(copied.split('"')[2]).toContain("ليست من نص القانون");
    expect(copied.endsWith("قضت المحكمة بعدم الدستورية.")).toBe(true);
  });

  it("quotes nothing for a repealed article", () => {
    const copied = citationCopyText({ ...citation, text: "", notes: ["المادة 3 ملغاة."] });
    expect(copied).not.toContain('"');
    expect(copied).toContain("المادة 3 ملغاة.");
  });

  it("is unchanged without notes", () => {
    expect(citationCopyText(citation)).toBe('القانون رقم 25 لسنة 1920 - المادة 3\n\n"نص المادة"');
  });
});

describe("toAssistantFields", () => {
  const reply = (notes?: string[]) =>
    toAssistantFields({
      kind: "answered",
      claims: [],
      citations: [
        { label: "S1", source_type: "law", source_name: "ق", article_number: "3", url: null, excerpt: "نص", notes },
      ],
      has_unsupported_claims: false,
      clarification_question: null,
      notice: null,
    }).citations?.[0];

  it("keeps the notes apart from the text", () => {
    expect(reply(["ملاحظة"])).toMatchObject({ text: "نص", notes: ["ملاحظة"] });
    expect(reply([])?.notes).toBeUndefined();
    expect(reply()?.notes).toBeUndefined();
  });
});
