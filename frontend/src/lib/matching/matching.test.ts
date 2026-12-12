/**
 * SCRUM-611: practice mode ranks lawyers with the same rules as the backend.
 * The budget examples are the backend's own (backend/tests/test_matching_rules.py),
 * and the ranking cases follow its scenario set (SCRUM-354), so a change on
 * one side that is not copied to the other fails here.
 */
import { describe, expect, it } from "vitest";
import { fromMatches } from "@/lib/intake/api";
import { parseBudget } from "./budget";
import { FALLBACK_AR, explain, yearsText } from "./explanation";
import { NEAREST_COUNT, matchLawyers, nextFreeSlotMinutes, type Candidate, type MatchResult } from "./rules";

// Monday 7 Dec 2026, 10:00 in Cairo (UTC+2 in winter).
const NOW = new Date("2026-12-07T10:00:00+02:00");

function slot(spec: string) {
  const days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
  const [day, hours] = spec.split(" ");
  const [start, end] = hours.split("-");
  return { weekday: days.indexOf(day), start, end };
}

function lawyer(n: number, fields: Partial<Omit<Candidate, "id">> & { slotSpecs?: string[] } = {}): Candidate {
  const { slotSpecs = [], ...rest } = fields;
  return {
    id: `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`,
    niches: ["labor"],
    feeMin: 300,
    feeMax: 600,
    yearsExperience: 5,
    city: "القاهرة",
    rating: null,
    slots: slotSpecs.map(slot),
    ...rest,
  };
}

const order = (result: MatchResult) => result.matches.map((m) => Number(m.candidate.id.slice(-12)));

describe("parseBudget: the backend's examples", () => {
  it.each([
    ["حوالي 5000 جنيه", 5000],
    ["حوالي ٥٠٠٠", 5000],
    ["من 3000 لـ 6000", 6000],
    ["من ٣٠٠٠ إلى ٦٠٠٠ جنيه", 6000],
    ["3,000", 3000],
    ["٣٬٥٠٠ جنيه", 3500],
    ["5 آلاف", 5000],
    ["حوالي ٣ ألاف", 3000],
    ["1.5 ألف", 1500],
    ["5.000 جنيه", 5000],
    ["5k", 5000],
    ["5000 كل شهر", 5000],
    ["٥٠٠٠ كده تقريبا", 5000],
    ["5000 الفلوس اللي معايا", 5000],
    ["ميزانيتي 500 جنيه ومحتاج قبل 2027", 500],
    ["اتصل 01012345678", null],
    ["من ٥٠٠ إلى ألف", 1000],
    ["من 500 لألف", 1000],
    ["ألف جنيه", 1000],
    ["الف", 1000],
    ["5 ألف", 5000],
    ["ألف وخمسمية", 1000],
    ["ألفين جنيه", null],
    ["مش عارف الفلوس", null],
    ["مش عارف", null],
    ["", null],
    [null, null],
    ["حاجة بسيطة", null],
    ["2 جلسات", null],
  ])("%s -> %s", (text, expected) => {
    expect(parseBudget(text)).toBe(expected);
  });
});

describe("matchLawyers: filters", () => {
  it("only the client's case type", () => {
    const result = matchLawyers(
      [lawyer(1, { rating: 4.5 }), lawyer(2, { rating: 4.8, feeMin: 800 }), lawyer(7, { niches: ["personal_status"] })],
      { niche: "labor", budgetMax: 1000 },
      NOW,
    );
    expect(order(result)).toEqual([2, 1]);
    expect(result.notes).toEqual([]);
    expect(result.matches.every((m) => m.nicheMatch && m.withinBudget)).toBe(true);
  });

  it.each([["unsure"], [null]])("case type %s: nobody filtered out, with a note", (niche) => {
    const result = matchLawyers([lawyer(1), lawyer(2, { niches: ["criminal"] })], { niche, budgetMax: 1000 }, NOW);
    expect(order(result)).toEqual([1, 2]);
    expect(result.notes).toEqual(["niche_unknown"]);
    expect(result.matches.some((m) => m.nicheMatch)).toBe(false);
  });

  it("nobody in the case type: empty, with a note", () => {
    const result = matchLawyers([lawyer(1)], { niche: "tax_customs", budgetMax: 1000 }, NOW);
    expect(result).toEqual({ matches: [], notes: ["no_niche_match"] });
  });

  it("lowest fee within the budget fits; equal to it fits too", () => {
    const result = matchLawyers(
      [lawyer(1, { feeMin: 500 }), lawyer(2, { feeMin: 501 }), lawyer(3, { feeMin: null, feeMax: 400 })],
      { niche: "labor", budgetMax: 500 },
      NOW,
    );
    expect(order(result)).toEqual([1, 3]);
  });

  it("no readable budget: nobody filtered by fees, with a note", () => {
    const result = matchLawyers([lawyer(1, { feeMin: 5000 }), lawyer(2, { feeMin: null, feeMax: null })], { niche: "labor", budgetMax: null }, NOW);
    expect(order(result)).toEqual([1, 2]);
    expect(result.notes).toEqual(["budget_unknown"]);
    expect(result.matches.every((m) => m.withinBudget === null)).toBe(true);
  });

  it("nobody fits: the closest fees, closest first, with a note", () => {
    const fees = [200, 300, 400, 500, 800];
    const result = matchLawyers(
      fees.map((feeMin, i) => lawyer(i + 1, { feeMin, rating: 5 - i * 0.1 })).reverse(),
      { niche: "labor", budgetMax: 100 },
      NOW,
    );
    expect(order(result)).toEqual([1, 2, 3]);
    expect(result.matches).toHaveLength(NEAREST_COUNT);
    expect(result.notes).toEqual(["no_budget_fit"]);
    expect(result.matches.every((m) => m.nearest && m.withinBudget === false)).toBe(true);
  });

  it("nobody in the case type has fees: shown unjudged, with a different note", () => {
    const result = matchLawyers(
      [lawyer(10, { feeMin: null, feeMax: null }), lawyer(9, { feeMin: null, feeMax: null, rating: 4.2 })],
      { niche: "labor", budgetMax: 2000 },
      NOW,
    );
    expect(order(result)).toEqual([9, 10]);
    expect(result.notes).toEqual(["no_fee_info"]);
  });
});

describe("matchLawyers: order", () => {
  const criteria = { niche: "labor", budgetMax: 1000 };

  it("rating first, unrated last, even when cheaper and free now", () => {
    const result = matchLawyers(
      [lawyer(4, { feeMin: 200, slotSpecs: ["mon 09:00-12:00"] }), lawyer(1, { rating: 4.5 })],
      criteria,
      NOW,
    );
    expect(order(result)).toEqual([1, 4]);
  });

  it("same rating: free sooner first, no slots last", () => {
    const result = matchLawyers(
      [
        lawyer(5, { rating: 4.5 }),
        lawyer(1, { rating: 4.5, slotSpecs: ["mon 12:00-14:00"] }),
        lawyer(3, { rating: 4.5, slotSpecs: ["mon 10:00-12:00"] }),
      ],
      criteria,
      NOW,
    );
    expect(order(result)).toEqual([3, 1, 5]);
  });

  it("time off is skipped", () => {
    const offToday: [Date, Date] = [new Date("2026-12-07T00:00:00+02:00"), new Date("2026-12-08T00:00:00+02:00")];
    const result = matchLawyers(
      [
        lawyer(11, { rating: 4.5, slotSpecs: ["mon 10:00-12:00"], blocks: [offToday] }),
        lawyer(1, { rating: 4.5, slotSpecs: ["mon 12:00-14:00"] }),
      ],
      criteria,
      NOW,
    );
    expect(order(result)).toEqual([1, 11]);
    expect(result.matches[1].nextSlotMinutes).toBe(7 * 24 * 60); // next Monday 10:00
  });

  it("a tie keeps the lower id first, whatever the input order", () => {
    const twin = { rating: 4, slotSpecs: ["tue 10:00-12:00"] };
    expect(order(matchLawyers([lawyer(17, twin), lawyer(16, twin)], criteria, NOW))).toEqual([16, 17]);
  });

  it("no paid placement: experience, city, fees and a sooner slot never beat a higher rating", () => {
    const result = matchLawyers(
      [
        lawyer(14, { niches: ["commercial"], feeMin: 2000, yearsExperience: 30, rating: 3.5, slotSpecs: ["mon 10:00-12:00"] }),
        lawyer(15, { niches: ["commercial"], feeMin: 2500, yearsExperience: 1, city: "المنيا", rating: 4.6, slotSpecs: ["fri 10:00-12:00"] }),
      ],
      { niche: "commercial", budgetMax: 5000 },
      NOW,
    );
    expect(order(result)).toEqual([15, 14]);
  });
});

describe("nextFreeSlotMinutes", () => {
  it("0 inside a slot, minutes to the next one, null without slots", () => {
    expect(nextFreeSlotMinutes([slot("mon 09:00-11:00")], NOW)).toBe(0);
    expect(nextFreeSlotMinutes([slot("mon 12:00-14:00")], NOW)).toBe(120);
    expect(nextFreeSlotMinutes([slot("tue 10:00-12:00")], NOW)).toBe(24 * 60);
    expect(nextFreeSlotMinutes([], NOW)).toBeNull();
  });

  // Expected values are the backend's own answers (Python, zoneinfo, fold=0).
  it("the hour that repeats when summer time ends: the earlier instant", () => {
    expect(nextFreeSlotMinutes([slot("thu 23:15-23:45")], new Date("2026-10-29T12:00:00Z"))).toBe(495);
  });

  it("the hour skipped when summer time starts: the offset from before", () => {
    const now = new Date("2026-04-23T12:00:00Z");
    expect(nextFreeSlotMinutes([slot("fri 00:15-00:45")], now)).toBe(615);
    expect(nextFreeSlotMinutes([slot("fri 00:00-02:00")], now)).toBe(600);
  });

  it("uses Cairo wall-clock time in summer (UTC+3)", () => {
    const summer = new Date("2026-07-06T10:00:00+03:00"); // a Monday
    expect(nextFreeSlotMinutes([slot("mon 12:00-14:00")], summer)).toBe(120);
  });
});

describe("explain: the why line from profile fields only", () => {
  const one = (c: Candidate, niche: string | null, budgetMax: number | null) =>
    matchLawyers([c], { niche, budgetMax }, NOW).matches[0];

  it("within budget, with every field", () => {
    const c = lawyer(2, { feeMin: 800, feeMax: 1500, yearsExperience: 12, rating: 4.8 });
    expect(explain(one(c, "labor", 1000), "labor")).toBe(
      "تخصص عمل وعمال، الأتعاب 800–1500 ج.م وتبدأ في حدود ميزانيتك، خبرة 12 سنة، التقييم 4.8 من 5، في القاهرة",
    );
  });

  it("nearest, no rating", () => {
    const c = lawyer(4, { feeMin: 200, feeMax: 500, yearsExperience: 1, city: "طنطا" });
    expect(explain(one(c, "labor", 100), "labor")).toBe(
      "تخصص عمل وعمال، الأتعاب 200–500 ج.م (الأقرب لميزانيتك)، خبرة سنة واحدة، في طنطا",
    );
  });

  it("unknown case type and budget: no case type, fees without a budget claim", () => {
    const c = lawyer(5, { feeMin: 500, feeMax: 1000, yearsExperience: 20, rating: 4 });
    expect(explain(one(c, "unsure", null), "unsure")).toBe(
      "الأتعاب 500–1000 ج.م، خبرة 20 سنة، التقييم 4 من 5، في القاهرة",
    );
  });

  it("only a lower fee, no city", () => {
    const c = lawyer(6, { feeMin: 450, feeMax: null, yearsExperience: 2, city: null, rating: 4 });
    expect(explain(one(c, "labor", 1000), "labor")).toBe(
      "تخصص عمل وعمال، الأتعاب من 450 ج.م وتبدأ في حدود ميزانيتك، خبرة سنتين، التقييم 4 من 5",
    );
  });

  it("an empty profile gets the fixed fallback", () => {
    const c = lawyer(18, { niches: ["civil"], feeMin: null, feeMax: null, yearsExperience: null, city: null });
    expect(explain(one(c, "unsure", null), "unsure")).toBe(FALLBACK_AR);
  });

  it.each([
    [null, null],
    [0, null],
    [1, "خبرة سنة واحدة"],
    [2, "خبرة سنتين"],
    [3, "خبرة 3 سنوات"],
    [10, "خبرة 10 سنوات"],
    [11, "خبرة 11 سنة"],
  ])("years %s -> %s", (years, text) => {
    expect(yearsText(years)).toBe(text);
  });
});

describe("fromMatches: the endpoint's answer, order kept", () => {
  it("maps every field and keeps the server's order", () => {
    const lawyerJson = (id: string, rating: number | null) => ({
      id,
      full_name: `محامٍ ${id}`,
      niches: ["labor"],
      city: null,
      fee_min: 300,
      fee_max: null,
      years_experience: null,
      bio: null,
      availability: [{ weekday: 0, start: "10:00", end: "12:00" }],
      rating,
      within_budget: true,
      nearest: false,
      explanation: "تخصص عمل وعمال",
    });
    const result = fromMatches({
      ranking_rule: "القاعدة",
      notes: [{ code: "budget_unknown", message_ar: "رسالة" }],
      // Deliberately not in rating order: the screen must not re-sort.
      lawyers: [lawyerJson("b", null), lawyerJson("a", 4.9)],
    });
    expect(result.rankingRule).toBe("القاعدة");
    expect(result.notes).toEqual([{ code: "budget_unknown", messageAr: "رسالة" }]);
    expect(result.lawyers.map((l) => l.id)).toEqual(["b", "a"]);
    expect(result.lawyers[1]).toMatchObject({
      fullName: "محامٍ a",
      feeMin: 300,
      feeMax: null,
      rating: 4.9,
      withinBudget: true,
      nearest: false,
      explanation: "تخصص عمل وعمال",
      availability: [{ weekday: 0, start: "10:00", end: "12:00" }],
    });
  });
});
