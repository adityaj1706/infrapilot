/**
 * The Findings tab's groups. Pure: the server has already classified each
 * finding, recorded why it needs a decision, and worked out what repair fixed.
 */
import type { components } from "../api/schema";

type Schemas = components["schemas"];
export type Finding = Schemas["Finding"];
export type FixedFinding = Schemas["FixedFinding"];
export type GoneFinding = Schemas["GoneFinding"];
export type RunFindings = Schemas["RunFindings"];

export interface FindingGroups {
  decision: Finding[]; // needs_user, and auto_fix left open when repair stopped
  fixed: FixedFinding[]; // gone AND linked to the applied patch that fixed it
  noLongerReported: GoneFinding[]; // gone, but no applied patch targeted it: never called "fixed"
  unclassified: Finding[]; // llm_fix: no rule for the check
  baseline: Finding[]; // accepted_baseline
  repairing: Finding[]; // auto_fix that repair handles in the next attempt
  internal: Finding[]; // the generated Terraform is wrong (fmt / validate)
}

const SEVERITY_ORDER = { high: 0, medium: 1, low: 2 } as const;

function bySeverity(a: Finding, b: Finding): number {
  return SEVERITY_ORDER[a.severity] - SEVERITY_ORDER[b.severity] || a.check_id.localeCompare(b.check_id);
}

/**
 * `final`: this is the run's last attempt and the run is settled, so an
 * auto_fix finding still here will not be repaired. In an earlier attempt (or
 * while the run is still working) the same finding is on its way to repair.
 */
export function groupFindings(data: RunFindings, final: boolean): FindingGroups {
  const g: FindingGroups = {
    decision: [], fixed: data.fixed, noLongerReported: data.no_longer_reported,
    unclassified: [], baseline: [], repairing: [], internal: [],
  };
  for (const f of data.findings) {
    switch (f.finding_class) {
      case "needs_user":
        g.decision.push(f);
        break;
      case "auto_fix":
        if (final || f.decision?.kind === "repair_stopped") g.decision.push(f);
        else g.repairing.push(f);
        break;
      case "llm_fix":
        g.unclassified.push(f);
        break;
      case "accepted_baseline":
        g.baseline.push(f);
        break;
      default: // "internal", or a class this frontend does not know yet: never hidden
        g.internal.push(f);
    }
  }
  for (const list of [g.decision, g.unclassified, g.baseline, g.repairing, g.internal]) list.sort(bySeverity);
  return g;
}

/** Findings that must be accepted with a reason before approval: every class but
 * accepted_baseline (internal never reaches READY, but would block too). */
export function blockerCount(g: FindingGroups): number {
  return g.decision.length + g.unclassified.length + g.internal.length;
}

/** "Findings (2 to decide · 3 fixed · 1 unclassified · 12 accepted)". */
export function tabLabel(g: FindingGroups | undefined): string {
  if (!g) return "Findings";
  return `Findings (${g.decision.length} to decide · ${g.fixed.length} fixed · ${g.unclassified.length} unclassified · ${g.baseline.length} accepted)`;
}

const DECISION_LABELS: Record<NonNullable<Finding["decision"]>["kind"], string> = {
  locked_by_user: "You stated this value",
  prod_public_lb: "Production-only rule",
  no_automatic_fix: "No automatic fix",
  repair_stopped: "Repair stopped",
};

/** Why a finding is the user's decision, as recorded when it happened. */
export function decisionWhy(f: Finding): { label: string; detail: string } {
  if (!f.decision) return { label: "Reason not recorded", detail: "This finding was stored before reasons were recorded." };
  return { label: DECISION_LABELS[f.decision.kind] ?? f.decision.kind, detail: f.decision.detail };
}

/** The rule's reason, or a visible gap for findings stored before reasons existed. */
export function ruleReason(f: Finding): string {
  return f.reason ?? "reason not recorded";
}
