/**
 * Publishing on the run page (Task 17). Pure: what to show once a run was
 * approved, either the pull request or why it was not created.
 */
import type { RunOut } from "../api/client";

export type PullRequest = NonNullable<RunOut["pr"]>;

/** The PR to link to: only for a PUBLISHED run that has one. */
export function prLink(run: Pick<RunOut, "status" | "pr">): PullRequest | null {
  return run.status === "PUBLISHED" && run.pr ? run.pr : null;
}

// The publisher's error classes (app.integrations.github, app.runs.steps.publishing), in plain words.
const PLAIN: Record<string, string> = {
  github_not_configured: "GitHub is not set up for InfraPilot: set GITHUB_TOKEN for the worker and restart it.",
  github_auth: "GitHub rejected the token. It may be wrong, expired or revoked; check GITHUB_TOKEN.",
  github_permission: "The token cannot write to this repository. It needs Contents and Pull requests read and write access.",
  repo_not_found: "The repository was not found, or the token cannot see it. Check the project's repository name.",
  invalid_repo: "The project's repository name is not valid. It must look like owner/name.",
  no_github_repo: "This project has no GitHub repository.",
  github_rate_limited: "GitHub's rate limit was reached. Wait a few minutes, then approve again.",
  github_unavailable: "GitHub did not respond. Approve again in a moment.",
  no_changes: "The repository already has exactly these files, so there is nothing to propose.",
  branch_changed: "Someone changed the pull request's branch while it was being updated. Approve again.",
  not_approved: "The approval was for an older version of the files. Review the findings and approve again.",
  publish_unavailable: "Publishing to GitHub was not available yet when this run was approved. Approve again.",
};

/** The server's message is shown under "Details", at most this many characters. */
export const MAX_DETAIL_CHARS = 300;

export interface PublishProblem {
  message: string; // plain words, shown first
  detail: string | null; // the server's own message, capped; shown collapsed, as plain text
}

function cap(text: string): string {
  return text.length <= MAX_DETAIL_CHARS ? text : text.slice(0, MAX_DETAIL_CHARS - 1) + "…";
}

/** Why the PR was not created, for a run that went back from PUBLISHING to READY. */
export function publishProblem(run: Pick<RunOut, "status" | "error">): PublishProblem | null {
  const e = run.error;
  if (run.status !== "READY" || !e || e.state !== "PUBLISHING") return null;
  const cls = typeof e.class === "string" ? e.class : "";
  const server = typeof e.message === "string" && e.message.trim() ? e.message : null;
  const plain = PLAIN[cls];
  // No plain words for this class: a generic sentence first, the server's text under Details.
  if (!plain) return { message: "Publishing failed. Try approving again.", detail: server === null ? null : cap(server) };
  return { message: plain, detail: server === null ? null : cap(server) };
}
