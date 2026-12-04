import { describe, expect, it } from "vitest";
import { type Finding, type RunFindings, blockerCount, decisionWhy, groupFindings, ruleReason, tabLabel } from "./findingGroups";

const f = (check_id: string, finding_class: Finding["finding_class"], extra: Partial<Finding> = {}): Finding => ({
  tool: "checkov", check_id, severity: "medium", resource: "aws_s3_bucket.a", file: "storage.tf",
  message: check_id, finding_class, reason: "r", decision: null, ...extra,
});

const data = (findings: Finding[], fixed: RunFindings["fixed"] = []): RunFindings =>
  ({ attempt: 1, validated: true, findings, fixed });

describe("groupFindings", () => {
  it("puts every class in its group and hides nothing", () => {
    const all = [f("A", "needs_user"), f("B", "llm_fix"), f("C", "accepted_baseline"), f("D", "internal"),
      f("E", "auto_fix", { decision: { kind: "repair_stopped", detail: "Automatic repair stopped: no progress." } })];
    const g = groupFindings(data(all), true);
    expect(g.decision.map((x) => x.check_id)).toEqual(["A", "E"]);
    expect(g.unclassified.map((x) => x.check_id)).toEqual(["B"]);
    expect(g.baseline.map((x) => x.check_id)).toEqual(["C"]);
    expect(g.internal.map((x) => x.check_id)).toEqual(["D"]);
    const shown = g.decision.length + g.unclassified.length + g.baseline.length + g.internal.length + g.repairing.length;
    expect(shown).toBe(all.length);
  });

  it("treats an open auto_fix as a decision only in a settled final attempt", () => {
    const open = f("CKV_AWS_19", "auto_fix");
    expect(groupFindings(data([open]), true).decision).toHaveLength(1);
    const earlier = groupFindings(data([open]), false);
    expect(earlier.decision).toHaveLength(0);
    expect(earlier.repairing).toHaveLength(1);
  });

  it("keeps a recorded repair_stopped decision even when not final", () => {
    const stopped = f("X", "auto_fix", { decision: { kind: "repair_stopped", detail: "d" } });
    expect(groupFindings(data([stopped]), false).decision).toHaveLength(1);
  });

  it("orders by severity, high first", () => {
    const g = groupFindings(data([f("L", "needs_user", { severity: "low" }), f("H", "needs_user", { severity: "high" })]), true);
    expect(g.decision.map((x) => x.check_id)).toEqual(["H", "L"]);
  });

  it("counts decisions and unclassified as blockers, never baseline", () => {
    const g = groupFindings(data([f("A", "needs_user"), f("B", "llm_fix"), f("C", "accepted_baseline")]), true);
    expect(blockerCount(g)).toBe(2);
    expect(tabLabel(g)).toBe("Findings (1 to decide · 0 fixed · 1 unclassified · 1 accepted)");
    expect(tabLabel(undefined)).toBe("Findings");
  });
});

describe("decisionWhy / ruleReason", () => {
  it("uses the recorded decision", () => {
    expect(decisionWhy(f("A", "needs_user", { decision: { kind: "locked_by_user", detail: "you said so" } })))
      .toEqual({ label: "You stated this value", detail: "you said so" });
    expect(decisionWhy(f("A", "needs_user", { decision: { kind: "prod_public_lb", detail: "d" } })).label)
      .toBe("Production-only rule");
  });

  it("says the reason was not recorded instead of guessing", () => {
    expect(decisionWhy(f("A", "needs_user", { decision: null })).label).toBe("Reason not recorded");
    expect(ruleReason(f("A", "needs_user", { reason: null }))).toBe("reason not recorded");
    expect(ruleReason(f("A", "needs_user", { reason: undefined }))).toBe("reason not recorded");
  });
});
