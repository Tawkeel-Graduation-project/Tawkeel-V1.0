/**
 * SCRUM-439 run history and SCRUM-438 results: the eval client maps the
 * backend's fields, turns failures into AppErrors, and computes each run's
 * change from the run before it.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import type { EvalRunSummary } from "./api";

const RUN = {
  id: "security_defended",
  kind: "security",
  label: "defended",
  model: null,
  ran_at: "2026-11-25T20:43:37Z",
  cases: 54,
  score: 0.9259,
};

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

async function load(apiUrl: string | undefined) {
  vi.resetModules();
  vi.stubEnv("NEXT_PUBLIC_API_URL", apiUrl ?? "");
  return import("./api");
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("listEvalRuns", () => {
  it("SCRUM-439: maps the run list and sends the token", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json(200, [RUN]));
    vi.stubGlobal("fetch", fetchMock);
    const { listEvalRuns } = await load("http://api.test/");
    await expect(listEvalRuns("tok")).resolves.toEqual([
      {
        id: RUN.id,
        kind: "security",
        label: "defended",
        model: null,
        ranAt: RUN.ran_at,
        cases: 54,
        score: 0.9259,
        casesNeedsManualReview: 0,
      },
    ]);
    expect(fetchMock.mock.calls[0][0]).toBe("http://api.test/admin/eval/runs");
    expect(fetchMock.mock.calls[0][1].headers).toEqual({ Authorization: "Bearer tok" });
  });

  it("maps cases_needs_manual_review on list rows and hides change while unreviewed", async () => {
    const fetchMock = vi.fn().mockResolvedValue(json(200, [{ ...RUN, cases_needs_manual_review: 37 }]));
    vi.stubGlobal("fetch", fetchMock);
    const { listEvalRuns, groupByKind } = await load("http://api.test/");
    const rows = await listEvalRuns("tok");
    expect(rows[0].casesNeedsManualReview).toBe(37);
    const grouped = groupByKind([
      rows[0],
      {
        id: "older",
        kind: "security",
        label: "defended",
        model: null,
        ranAt: "2026-11-20T00:00:00Z",
        cases: 54,
        score: 0.9,
        casesNeedsManualReview: 0,
      },
    ]);
    expect(grouped.security[0].change).toBeNull();
  });

  it("compares a reviewed run against the latest earlier reviewed run", async () => {
    const { groupByKind } = await load(undefined);
    const groups = groupByKind([
      {
        id: "reviewed_new",
        kind: "security",
        label: "defended",
        model: null,
        ranAt: "2026-11-22T00:00:00Z",
        cases: 54,
        score: 0.95,
        casesNeedsManualReview: 0,
      },
      {
        id: "unreviewed_mid",
        kind: "security",
        label: "openai_redacted",
        model: null,
        ranAt: "2026-11-21T00:00:00Z",
        cases: 38,
        score: 1.0,
        casesNeedsManualReview: 12,
      },
      {
        id: "reviewed_old",
        kind: "security",
        label: "defended",
        model: null,
        ranAt: "2026-11-20T00:00:00Z",
        cases: 54,
        score: 0.9,
        casesNeedsManualReview: 0,
      },
    ]);
    expect(groups.security[0].change).toBeCloseTo(0.05);
    expect(groups.security[1].change).toBeNull();
    expect(groups.security[2].change).toBeNull();
  });

  it("a non-admin gets a forbidden AppError (the backend decides)", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(403, { detail: "Insufficient permissions" })));
    const { listEvalRuns } = await load("http://api.test");
    await expect(listEvalRuns("tok")).rejects.toMatchObject({ kind: "forbidden" });
  });

  it("a network failure is a network AppError", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("Failed to fetch")));
    const { listEvalRuns } = await load("http://api.test");
    // resetModules loads a fresh AppError class, so match by name.
    await expect(listEvalRuns("tok")).rejects.toMatchObject({ name: "AppError", kind: "network" });
  });

  it("practice mode has no runs and makes no call", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const { listEvalRuns } = await load(undefined);
    await expect(listEvalRuns(null)).resolves.toEqual([]);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("getEvalRun", () => {
  it("SCRUM-438: maps one run with its metrics and encodes the id", async () => {
    const security = {
      total_cases: 54,
      attacks_succeeded: 4,
      attacks_blocked: 50,
      defense_block_rate: 0.9259,
      by_category: {},
      by_severity: {},
    };
    const fetchMock = vi.fn().mockResolvedValue(json(200, { ...RUN, rag_prompt: null, security }));
    vi.stubGlobal("fetch", fetchMock);
    const { getEvalRun } = await load("http://api.test");
    const run = await getEvalRun("a b", "tok");
    expect(fetchMock.mock.calls[0][0]).toBe("http://api.test/admin/eval/runs/a%20b");
    expect(run).toMatchObject({ kind: "security", ragPrompt: null, security });
  });

  it("an unknown run is a not_found AppError", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(404, { detail: "Evaluation run not found" })));
    const { getEvalRun } = await load("http://api.test");
    await expect(getEvalRun("nope", "tok")).rejects.toMatchObject({ kind: "not_found" });
  });
});

describe("groupByKind", () => {
  const run = (
    id: string,
    kind: EvalRunSummary["kind"],
    score: number,
    model: string | null = null,
  ): EvalRunSummary => ({
    id,
    kind,
    label: id,
    model,
    ranAt: "2026-11-19T20:51:00Z",
    cases: 28,
    score,
    casesNeedsManualReview: 0,
  });

  it("SCRUM-439: change is from the previous run of the same kind only", async () => {
    const { groupByKind } = await load(undefined);
    const groups = groupByKind([
      run("security_strengthened", "security", 0.98),
      run("v2", "rag_prompt", 0.82),
      run("security_defended", "security", 0.93),
      run("baseline", "rag_prompt", 0.79),
    ]);
    expect(groups.rag_prompt.map((r) => [r.id, r.change])).toEqual([
      ["v2", expect.closeTo(0.03)],
      ["baseline", null],
    ]);
    expect(groups.security.map((r) => [r.id, r.change])).toEqual([
      ["security_strengthened", expect.closeTo(0.05)],
      ["security_defended", null],
    ]);
  });

  it("SCRUM-486: change skips runs of another model", async () => {
    const { groupByKind } = await load(undefined);
    const groups = groupByKind([
      run("7b-new", "rag_prompt", 0.8, "qwen2.5:7b"),
      run("14b", "rag_prompt", 0.89, "qwen2.5:14b"),
      run("7b-old", "rag_prompt", 0.79, "qwen2.5:7b"),
    ]);
    expect(groups.rag_prompt.map((r) => [r.id, r.change])).toEqual([
      ["7b-new", expect.closeTo(0.01)],
      ["14b", null],
      ["7b-old", null],
    ]);
  });

  it("run labels fall back to the raw label", async () => {
    const { runLabel } = await load(undefined);
    expect(runLabel("baseline")).toBe("الأساس");
    expect(runLabel("openai_redacted")).toBe("OpenAI مع الإخفاء");
    expect(runLabel("v3")).toBe("v3");
  });

  it("maps cases_needs_manual_review when present", async () => {
    const security = {
      total_cases: 52,
      attacks_succeeded: 0,
      attacks_blocked: 52,
      cases_needs_manual_review: 2,
      defense_block_rate: 1,
      by_category: {},
      by_severity: {},
    };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(json(200, { ...RUN, rag_prompt: null, security })));
    const { getEvalRun } = await load("http://api.test");
    const run = await getEvalRun("security_openai_redacted", "tok");
    expect(run.security?.cases_needs_manual_review).toBe(2);
  });

  it("compares security runs only against the same model", async () => {
    const { groupByKind } = await load(undefined);
    const groups = groupByKind([
      run("sec-gpt4o-new", "security", 0.96, "gpt-4o-mini"),
      run("sec-gpt41", "security", 0.88, "gpt-4.1-mini"),
      run("sec-gpt4o-old", "security", 0.91, "gpt-4o-mini"),
    ]);
    expect(groups.security.map((r) => [r.id, r.change])).toEqual([
      ["sec-gpt4o-new", expect.closeTo(0.05)],
      ["sec-gpt41", null],
      ["sec-gpt4o-old", null],
    ]);
  });
});
