import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client";
import {
  MAX_REASON_CHARS, approvalState, blockersOf, effectiveReasons, explainApproveError, findingKey, reasonError,
  toAcceptances,
} from "./approval";
import { type Finding, groupFindings } from "./findingGroups";

const f = (check_id: string, finding_class: Finding["finding_class"], resource = "aws_s3_bucket.a"): Finding => ({
  tool: "checkov", check_id, severity: "low", resource, file: "storage.tf", message: check_id, finding_class,
  reason: "r", decision: null,
});

const groups = (findings: Finding[]) =>
  groupFindings({ attempt: 2, validated: true, findings, fixed: [], no_longer_reported: [] }, true);

const A = f("A", "needs_user");
const BLOCKERS = blockersOf(groups([A, f("B", "llm_fix"), f("C", "auto_fix"),
  f("D", "internal"), f("E", "accepted_baseline")]));

describe("blockersOf", () => {
  it("is every class but accepted_baseline", () => {
    expect(BLOCKERS.map((x) => x.check_id).sort()).toEqual(["A", "B", "C", "D"]);
  });
  it("lists a check reported twice on one resource once", () => {
    const twice = { ...f("A", "needs_user"), tool: "tflint" as const };
    expect(blockersOf(groups([f("A", "needs_user"), twice]))).toHaveLength(1);
  });
});

describe("reasonError", () => {
  it.each(["", "   ", "\n\t", "\u00a0\u3000\n\t\r", "\u2028\u2029\u2003"])("refuses a blank reason %j", (t) => {
    expect(reasonError(t)).toMatch(/Write why/);
  });
  it("counts the limit after trimming", () => {
    expect(reasonError("  " + "x".repeat(MAX_REASON_CHARS) + "  ")).toBeNull();
    expect(reasonError("x".repeat(MAX_REASON_CHARS + 1))).toMatch(/501/);
  });
  it("accepts a real reason", () => expect(reasonError("internal tool, no user data")).toBeNull());
  it("trims Unicode spaces and keeps inner line breaks, like the API", () => {
    expect(reasonError("\u2003".repeat(20) + "x".repeat(MAX_REASON_CHARS) + "\n\n")).toBeNull();
    expect(reasonError("\u00a0 first line\nsecond line \u3000")).toBeNull();
  });
});

describe("approvalState", () => {
  const all = Object.fromEntries(BLOCKERS.map((b) => [findingKey(b), "ok"]));

  it("is enabled only in READY with every blocker given a valid reason", () => {
    expect(approvalState("READY", BLOCKERS, all)).toEqual({ canApprove: true, total: 4, ready: 4 });
    expect(approvalState("PUBLISHING", BLOCKERS, all).canApprove).toBe(false);
    expect(approvalState("VALIDATING", BLOCKERS, all).canApprove).toBe(false);
  });
  it("is disabled while one reason is missing, blank or too long", () => {
    const key = findingKey(A);
    for (const bad of [undefined, "  ", "x".repeat(MAX_REASON_CHARS + 1)]) {
      const reasons = { ...all, [key]: bad as string };
      if (bad === undefined) delete reasons[key];
      expect(approvalState("READY", BLOCKERS, reasons)).toEqual({ canApprove: false, total: 4, ready: 3 });
    }
  });
  it("is enabled in READY with no blockers at all", () => {
    expect(approvalState("READY", [], {}).canApprove).toBe(true);
  });
});

describe("toAcceptances and effectiveReasons", () => {
  it("sends trimmed reasons keyed by check and resource", () => {
    expect(toAcceptances([A], { [findingKey(A)]: "  why  " })).toEqual([
      { check_id: "A", resource: "aws_s3_bucket.a", reason: "why" }]);
  });
  it("refills reasons stored for the same attempt only, and typing wins", () => {
    const stored = { attempt: 2, findings: [{ tool: "checkov", check_id: "A", resource: "aws_s3_bucket.a",
      severity: "low", message: "m", reason: "earlier" }] };
    const key = findingKey({ check_id: "A", resource: "aws_s3_bucket.a" });
    expect(effectiveReasons({}, stored, 2)[key]).toBe("earlier");
    expect(effectiveReasons({}, stored, 3)[key]).toBeUndefined();
    expect(effectiveReasons({ [key]: "new" }, stored, 2)[key]).toBe("new");
  });
});

describe("explainApproveError", () => {
  it("names each finding the server rejected", () => {
    const err = new ApiError(409, "approval_incomplete", "x", {
      missing: [{ check_id: "A", resource: "r1" }], blank: [{ check_id: "B", resource: "r2" }],
      duplicate: [], unmatched: [{ check_id: "Z", resource: "r3" }],
    });
    expect(explainApproveError(err).items).toEqual([
      "A on r1: needs a reason", "B on r2: the reason is empty", "Z on r3: no longer an open finding; reload the page"]);
  });
  it("links the active run", () => {
    const p = explainApproveError(new ApiError(409, "run_active", "x", { active_run_id: "abc" }));
    expect(p.activeRunId).toBe("abc");
    expect(p.message).toMatch(/Another run in this project is still working/);
  });
  it("explains not READY and falls back to the message", () => {
    expect(explainApproveError(new ApiError(409, "not_ready", "x", { status: "PUBLISHING" })).message).toMatch(/PUBLISHING/);
    expect(explainApproveError(new ApiError(0, "network_error", "Cannot reach the API")).message).toBe("Cannot reach the API");
  });
  it("explains a project without a GitHub repository", () => {
    const p = explainApproveError(new ApiError(409, "no_github_repo", "no repo", {}));
    expect(p.message).toMatch(/no GitHub repository/);
    expect(p.items).toEqual([]);
  });
});
