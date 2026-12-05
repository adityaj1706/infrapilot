import { describe, expect, it } from "vitest";
import { formatEvent, type RunEvent } from "./timeline";

const ev = (type: string, payload: Record<string, unknown>): RunEvent =>
  ({ id: 1, type, payload, created_at: "2026-12-01T10:00:00Z" });

describe("formatEvent", () => {
  it("formats publishing: the PR opened, or why not", () => {
    expect(formatEvent(ev("published", { url: "https://github.com/a/b/pull/7", number: 7, branch: "infrapilot/run-abc" })))
      .toEqual({ title: "Pull request opened", detail: "#7 on infrapilot/run-abc", tone: "ok" });
    expect(formatEvent(ev("publish_failed", { class: "github_auth", message: "GitHub rejected the token (401)" })))
      .toEqual({ title: "Pull request not created", detail: "GitHub rejected the token (401)", tone: "bad" });
  });

  it("labels a replayed run so it is never taken for a real one", () => {
    const e = formatEvent(ev("replay", { message: "Replay mode: recorded responses" }));
    expect(e.title).toBe("Replay mode: recorded responses");
    expect(e.detail).toContain("fake pull request");
  });

  it("formats the created event as the start at QUEUED", () => {
    expect(formatEvent(ev("created", { status: "QUEUED" }))).toEqual(
      { title: "Queued", detail: "Run created", tone: "neutral" });
  });

  it("formats a status change with readable names and the target's tone", () => {
    expect(formatEvent(ev("status", { from: "ESTIMATING", to: "READY" }))).toEqual(
      { title: "Estimating → Ready", detail: null, tone: "ok" });
  });

  it("shows the error class and message of a failing transition", () => {
    const e = formatEvent(ev("status", {
      from: "PARSING", to: "FAILED",
      error: { state: "PARSING", class: "llm_unavailable", message: "the model did not answer" },
    }));
    expect(e).toEqual({ title: "Parsing → Failed", detail: "llm_unavailable: the model did not answer", tone: "bad" });
  });

  it("keeps an unknown status as its raw name", () => {
    expect(formatEvent(ev("status", { from: "READY", to: "ARCHIVED" })).title).toBe("Ready → ARCHIVED");
  });

  it("summarises the parsed counts with plurals", () => {
    expect(formatEvent(ev("parsed", { buckets: 2, databases: 1, services: 0, assumptions: 1, unsupported: 0 })).detail)
      .toBe("2 buckets, 1 database, 0 services, 1 assumption, 0 unsupported");
  });

  it("names the parsing model and marks a fallback", () => {
    const counts = { buckets: 1, databases: 0, services: 0, assumptions: 0, unsupported: 0 };
    expect(formatEvent(ev("parsed", { ...counts, model: "gemini-3.6-flash", fallback: false })).detail)
      .toBe("Parsed by gemini-3.6-flash. 1 bucket, 0 databases, 0 services, 0 assumptions, 0 unsupported");
    expect(formatEvent(ev("parsed", { ...counts, model: "gemini-lite", fallback: true })).detail)
      .toMatch(/^Parsed by gemini-lite \(fallback\)\. /);
    expect(formatEvent(ev("parsed", { ...counts, model: "fake", fallback: false })).detail).toMatch(/^Parsed by fake\. /);
  });

  it("formats an applied repair in words with its check id", () => {
    const e = formatEvent(ev("repair", { attempt: 1, path: "/buckets/0/encryption", from: false, to: true,
      by: "rule", finding: "CKV_AWS_19", applied: true }), { buckets: [{ name: "uploads" }] });
    expect(e).toEqual({ title: "Encryption turned on for bucket uploads (CKV_AWS_19)",
      detail: "encryption: false → true, by a rule, attempt 1", tone: "ok" });
  });

  it("formats a patch refused by the lock as the user's decision", () => {
    const e = formatEvent(ev("repair", { attempt: 1, path: "/databases/0/deletion_protection", from: false, to: true,
      by: "rule", finding: "CKV_AWS_293", applied: false, why: "locked_by_user" }), { databases: [{ name: "orders" }] });
    expect(e.title).toBe("Kept your deletion_protection for database orders (CKV_AWS_293)");
    expect(e.detail).toBe("rule wanted deletion_protection: false → true; you stated this value, so it is your decision (attempt 1)");
    expect(e.tone).toBe("muted");
  });

  it("formats a cost estimate with the monthly total and marks a cached one", () => {
    expect(formatEvent(ev("cost", { source: "infracost", monthly_total: "122.8221", currency: "USD", cached: false })))
      .toEqual({ title: "Estimated $122.82/month", detail: "Infracost, list prices", tone: "ok" });
    expect(formatEvent(ev("cost", { source: "infracost", monthly_total: "58.95", currency: "USD", cached: true }))
      .detail).toBe("Infracost, list prices (cached)");
  });

  it("formats an unavailable cost with its reason", () => {
    expect(formatEvent(ev("cost", { source: "unavailable", reason: "timeout", message: "Infracost did not finish within 60 s" })))
      .toEqual({ title: "Cost unavailable", detail: "Infracost did not finish within 60 s", tone: "muted" });
  });

  it("falls back to the raw payload for a cost event it cannot read", () => {
    expect(formatEvent(ev("cost", { source: "infracost" })).title).toBe("cost");
  });

  it("formats repair_stopped with the reason in plain words", () => {
    expect(formatEvent(ev("repair_stopped", { attempt: 3, reason: "cap" })))
      .toEqual({ title: "Repair stopped: attempt limit reached", detail: "after attempt 3", tone: "muted" });
    expect(formatEvent(ev("repair_stopped", { attempt: 2, reason: "cycle" })).title).toBe("Repair stopped: spec already tried");
  });

  it("falls back to the generic entry for a repair event without a path", () => {
    expect(formatEvent(ev("repair", { attempt: 1 })).title).toBe("repair");
  });

  it("formats cancel requests and recoveries", () => {
    expect(formatEvent(ev("cancel_requested", { status: "VALIDATING" })).detail).toBe("while Validating");
    expect(formatEvent(ev("recovered", { status: "PARSING", recovery: 2 })).detail)
      .toBe("restarting Parsing (recovery 2)");
  });

  it("falls back to the type and a truncated payload for unknown events", () => {
    const e = formatEvent(ev("tool_output", { stderr: "x".repeat(500) }));
    expect(e.title).toBe("tool_output");
    expect(e.detail!.length).toBe(200);
    expect(e.detail!.endsWith("…")).toBe(true);
  });

  it("does not crash on a payload with wrong types", () => {
    expect(formatEvent(ev("status", { from: 3, to: null, error: "boom" }))).toEqual(
      { title: "? → ?", detail: null, tone: "neutral" });
  });
});
