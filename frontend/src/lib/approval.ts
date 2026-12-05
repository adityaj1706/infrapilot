/**
 * The review gate on the run page (Task 16). Pure: the server decides at
 * POST /runs/{id}/approve; this only mirrors its rules so the button is
 * enabled exactly when the request can succeed, and explains its 409s.
 */
import type { components } from "../api/schema";
import { ApiError } from "../api/client";
import type { Finding, FindingGroups } from "./findingGroups";
import type { RunStatus } from "./status";

type Schemas = components["schemas"];
export type AcceptanceIn = Schemas["AcceptanceIn"];
export type Approval = Schemas["Approval"];

/** Same limit as the API (app.runs.approval.MAX_REASON_CHARS), counted after trimming. */
export const MAX_REASON_CHARS = 500;

/** Reasons typed on the page, by findingKey. */
export type Reasons = Record<string, string>;

/** The API matches an acceptance to a finding on (check_id, resource). */
export function findingKey(f: { check_id: string; resource: string }): string {
  return `${f.check_id}\u0000${f.resource}`;
}

/** Every open finding of the final attempt that needs a reason: all but accepted_baseline. */
export function blockersOf(g: FindingGroups): Finding[] {
  const seen = new Set<string>();
  return [...g.decision, ...g.unclassified, ...g.internal].filter((f) => {
    const k = findingKey(f);
    if (seen.has(k)) return false; // two tools, same check and resource: one acceptance covers both
    seen.add(k);
    return true;
  });
}

/** Why a reason cannot be sent yet, or null when it can. */
export function reasonError(text: string): string | null {
  const n = text.trim().length;
  if (n === 0) return "Write why you accept this finding.";
  if (n > MAX_REASON_CHARS) return `Shorten the reason to ${MAX_REASON_CHARS} characters (now ${n}).`;
  return null;
}

/** Typed reasons over the ones stored at the last approval of this same attempt. */
export function effectiveReasons(typed: Reasons, stored: Approval | null | undefined,
                                 latestAttempt: number | undefined): Reasons {
  const out: Reasons = {};
  if (stored && stored.attempt === latestAttempt) {
    for (const a of stored.findings ?? []) out[findingKey(a)] = a.reason;
  }
  return { ...out, ...typed };
}

export interface ApprovalState {
  canApprove: boolean;
  total: number;
  ready: number; // blockers whose reason is valid
}

export function approvalState(status: RunStatus, blockers: Finding[], reasons: Reasons): ApprovalState {
  const ready = blockers.filter((f) => reasonError(reasons[findingKey(f)] ?? "") === null).length;
  return { canApprove: status === "READY" && ready === blockers.length, total: blockers.length, ready };
}

export function toAcceptances(blockers: Finding[], reasons: Reasons): AcceptanceIn[] {
  return blockers.map((f) => ({ check_id: f.check_id, resource: f.resource, reason: (reasons[findingKey(f)] ?? "").trim() }));
}

export interface ApproveProblem {
  message: string;
  items: string[]; // one line per finding the server named
  activeRunId: string | null; // link to the run holding the project's active slot
}

interface Ref { check_id: string; resource: string }

function refs(details: Record<string, unknown>, key: string): Ref[] {
  const v = details[key];
  if (!Array.isArray(v)) return [];
  return v.filter((x): x is Ref => typeof x === "object" && x !== null && typeof x.check_id === "string"
    && typeof x.resource === "string");
}

/** The API's answer to a failed approve, in plain words. */
export function explainApproveError(err: unknown): ApproveProblem {
  const none = { items: [], activeRunId: null };
  if (!(err instanceof ApiError)) return { ...none, message: "Something went wrong. Try again." };
  const d = err.details;
  switch (err.code) {
    case "approval_incomplete": {
      const line = (why: string) => (r: Ref) => `${r.check_id} on ${r.resource}: ${why}`;
      return {
        message: "The pull request was not created. Some findings need attention:",
        items: [
          ...refs(d, "missing").map(line("needs a reason")),
          ...refs(d, "blank").map(line("the reason is empty")),
          ...refs(d, "duplicate").map(line("accepted more than once")),
          ...refs(d, "unmatched").map(line("no longer an open finding; reload the page")),
        ],
        activeRunId: null,
      };
    }
    case "run_active":
      return {
        message: "Another run in this project is still working. Wait for it to finish, then try again.",
        items: [],
        activeRunId: typeof d.active_run_id === "string" ? d.active_run_id : null,
      };
    case "no_github_repo":
      return { ...none, message: "This project has no GitHub repository, so there is nowhere to open the pull request. Create a project with a repository (owner/name) and run the request there." };
    case "not_ready":
      return { ...none, message: `This run is ${typeof d.status === "string" ? d.status : "no longer READY"}, so it cannot be approved now.` };
    case "validation_error":
      return { ...none, message: `A reason is too long (over ${MAX_REASON_CHARS} characters) or the request is malformed.` };
    default:
      return { ...none, message: err.message };
  }
}
