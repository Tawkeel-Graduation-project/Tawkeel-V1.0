import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { Intake, SentRequest } from "@/lib/intake/api";
import type { RequestStatus } from "@/lib/requests/status";
import { intakeStage } from "@/lib/intake/stage";
import { IntakeStageBadge } from "./intake-stage-badge";

/**
 * SCRUM-608 (SCRUM-442 walkthrough): after the approved summary was sent,
 * the request page still said «تمت الموافقة على الملخص», because the stage
 * was read from the intake phase only, which stays APPROVED.
 */

function request(status: RequestStatus): SentRequest {
  return {
    id: "r1",
    lawyerId: "l1",
    status,
    createdAt: "2026-12-06T10:00:00Z",
    respondedAt: status === "sent" ? null : "2026-12-06T12:00:00Z",
    declineReason: null,
  };
}

type StageInput = Pick<Intake, "phase" | "request">;

function renderStage(intake: StageInput) {
  return render(<IntakeStageBadge intake={intake} />);
}

describe("IntakeStageBadge", () => {
  it.each([
    ["INTAKE", "جمع معلومات القضية"],
    ["SUMMARY_REVIEW", "مراجعة الملخص"],
    ["APPROVED", "تمت الموافقة على الملخص"],
  ] as const)("before sending, shows the intake phase %s", (phase, label) => {
    renderStage({ phase, request: null });
    expect(screen.getByText(label)).toBeDefined();
  });

  it.each([
    ["sent", "أُرسل الطلب إلى المحامي"],
    ["accepted", "قبل المحامي الطلب"],
    ["declined", "اعتذر المحامي عن الطلب"],
  ] as const)("after sending, shows the request status %s", (status, label) => {
    const { container } = renderStage({ phase: "APPROVED", request: request(status) });
    expect(screen.getByText(label)).toBeDefined();
    expect(screen.queryByText("تمت الموافقة على الملخص")).toBeNull();
    expect(container.querySelector(`[data-stage="request:${status}"]`)).not.toBeNull();
  });

  it("renders nothing without a phase or request", () => {
    const { container } = renderStage({ phase: null, request: null });
    expect(container.textContent).toBe("");
  });
});

describe("intakeStage", () => {
  it("uses the request's status colour", () => {
    expect(intakeStage({ phase: "APPROVED", request: request("accepted") })?.tone).toBe("success");
    expect(intakeStage({ phase: "APPROVED", request: request("declined") })?.tone).toBe("danger");
    expect(intakeStage({ phase: "APPROVED", request: request("sent") })?.tone).toBe("info");
  });

  it("labels the older backend statuses too", () => {
    expect(intakeStage({ phase: "APPROVED", request: request("pending") })?.label).toBe(
      "أُرسل الطلب إلى المحامي",
    );
    expect(intakeStage({ phase: "APPROVED", request: request("expired") })?.label).toBe(
      "انتهت مهلة رد المحامي",
    );
  });
});
