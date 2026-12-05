import { describe, expect, it } from "vitest";
import type { RunOut } from "../api/client";
import { MAX_DETAIL_CHARS, prLink, publishProblem } from "./publish";

const PR = { url: "https://github.com/acme/infra/pull/7", number: 7, branch: "infrapilot/run-abc" };
const err = (cls: string, message = "server says") => ({ state: "PUBLISHING", class: cls, message });

describe("prLink", () => {
  it("links the PR of a PUBLISHED run", () => {
    expect(prLink({ status: "PUBLISHED", pr: PR })).toEqual(PR);
  });

  it("shows nothing before publishing or without a PR", () => {
    expect(prLink({ status: "PUBLISHING", pr: PR })).toBeNull();
    expect(prLink({ status: "READY", pr: null })).toBeNull();
    expect(prLink({ status: "PUBLISHED", pr: null })).toBeNull();
  });
});

describe("publishProblem", () => {
  it("explains a bounced publish in plain words and keeps the server's message", () => {
    expect(publishProblem({ status: "READY", error: err("github_auth", "GitHub rejected the token (401)") })).toEqual({
      message: "GitHub rejected the token. It may be wrong, expired or revoked; check GITHUB_TOKEN.",
      detail: "GitHub rejected the token (401)",
    });
    expect(publishProblem({ status: "READY", error: err("github_not_configured") })?.message).toMatch(/GITHUB_TOKEN/);
    expect(publishProblem({ status: "READY", error: err("repo_not_found") })?.message).toMatch(/repository name/);
    expect(publishProblem({ status: "READY", error: err("github_rate_limited") })?.message).toMatch(/Wait a few minutes/);
  });

  it("puts plain words first and the server's message under Details for an unknown class", () => {
    expect(publishProblem({ status: "READY", error: err("worker_error", "KeyError: 'x'") }))
      .toEqual({ message: "Publishing failed. Try approving again.", detail: "KeyError: 'x'" });
    expect(publishProblem({ status: "READY", error: { state: "PUBLISHING", class: "x", message: "  " } }))
      .toEqual({ message: "Publishing failed. Try approving again.", detail: null });
  });

  it("caps the details at about 300 characters", () => {
    const long = "x".repeat(1000);
    const p = publishProblem({ status: "READY", error: err("github_error", long) });
    expect(p?.detail).toHaveLength(MAX_DETAIL_CHARS);
    expect(p?.detail?.endsWith("…")).toBe(true);
    expect(publishProblem({ status: "READY", error: err("github_error", "x".repeat(300)) })?.detail).toHaveLength(300);
  });

  it("explains a branch that changed while publishing", () => {
    expect(publishProblem({ status: "READY", error: err("branch_changed", "the branch changed while publishing; approve again") }))
      .toEqual({ message: "Someone changed the pull request's branch while it was being updated. Approve again.",
                 detail: "the branch changed while publishing; approve again" });
  });

  it("is only for READY runs whose error came from PUBLISHING", () => {
    expect(publishProblem({ status: "PUBLISHING", error: err("github_auth") })).toBeNull();
    expect(publishProblem({ status: "PUBLISHED", error: null })).toBeNull();
    expect(publishProblem({ status: "READY", error: null })).toBeNull();
    const failed: Pick<RunOut, "status" | "error"> = { status: "FAILED", error: { state: "VALIDATING", class: "sandbox_error", message: "x" } };
    expect(publishProblem(failed)).toBeNull();
    expect(publishProblem({ status: "READY", error: { state: "ESTIMATING", class: "github_auth", message: "x" } })).toBeNull();
  });
});
