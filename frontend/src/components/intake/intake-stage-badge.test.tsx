// @vitest-environment happy-dom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { Intake, SentRequest } from "@/lib/intake/api";
import type { RequestStatus } from "@/lib/requests/status";
import { BEFORE_SENDING_NOTE, intakeStage, intakeStageDescription, intakeStageNote } from "@/lib/intake/stage";
import { REQUEST_STATUS_MESSAGES } from "@/lib/requests/status";
import { IntakeStageBadge } from "./intake-stage-badge";

/**
 * SCRUM-608 (SCRUM-442 walkthrough): after the approved summary was sent,
 * the request page still said «تمت الموافقة على الملخص», because the stage
 * was read from the intake phase only, which stays APPROVED.
 */

afterEach(cleanup);

function request(status: RequestStatus, declinedBySystem = false): SentRequest {
  return {
    id: "r1",
    lawyerId: "l1",
    status,
    createdAt: "2026-12-06T10:00:00Z",
    respondedAt: status === "sent" ? null : "2026-12-06T12:00:00Z",
    declineReason: null,
    declinedBySystem,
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

  it("does not say the lawyer declined when the platform closed the request", () => {
    const intake = { phase: "APPROVED" as const, request: request("declined", true) };
    renderStage(intake);
    expect(screen.getByText("المحامي لم يعد متاحًا")).toBeDefined();
    expect(screen.queryByText("اعتذر المحامي عن الطلب")).toBeNull();
    expect(intakeStageNote(intake)).not.toBe(REQUEST_STATUS_MESSAGES.declined);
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

describe("intakeStageNote", () => {
  it("promises nothing is sent before a request exists", () => {
    expect(intakeStageNote({ request: null })).toBe(BEFORE_SENDING_NOTE);
  });

  it("drops the promise once the request is sent and follows its status", () => {
    for (const status of ["sent", "accepted", "declined"] as const) {
      const note = intakeStageNote({ request: request(status) });
      expect(note).toBe(REQUEST_STATUS_MESSAGES[status]);
      expect(note).not.toBe(BEFORE_SENDING_NOTE);
    }
  });
});

describe("intakeStageDescription", () => {
  const collecting = "نجمع الآن معلومات قضيتك لتجهيز طلب واضح للمحامي.";

  it("says information is being collected only while it is", () => {
    expect(intakeStageDescription({ phase: "INTAKE", request: null })).toBe(collecting);
    expect(intakeStageDescription({ phase: null, request: null })).toBe(collecting);
    expect(intakeStageDescription({ phase: "SUMMARY_REVIEW", request: null })).toContain("راجع ملخص قضيتك");
    expect(intakeStageDescription({ phase: "APPROVED", request: null })).toContain("اختر المحامي");
  });

  it.each([
    ["sent", "متابعة حالة طلبك"],
    ["accepted", "تفاصيل طلبك"],
    ["declined", "محامٍ آخر"],
    ["expired", "محامٍ آخر"],
  ] as const)("follows the request once it is %s", (status, text) => {
    expect(intakeStageDescription({ phase: "APPROVED", request: request(status) })).toContain(text);
  });
});
