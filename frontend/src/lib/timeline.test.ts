import { describe, expect, it } from "vitest";
import { formatEvent, type RunEvent } from "./timeline";

const ev = (type: string, payload: Record<string, unknown>): RunEvent =>
  ({ id: 1, type, payload, created_at: "2026-12-01T10:00:00Z" });

describe("formatEvent", () => {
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
