import { describe, expect, it } from "vitest";
import { formatElapsed, isCancelable, isRunStatus, isSettled, type RunStatus, statusBadge } from "./status";

const ALL: RunStatus[] = ["QUEUED", "PARSING", "GENERATING", "VALIDATING", "REPAIRING", "ESTIMATING",
  "READY", "PUBLISHING", "PUBLISHED", "REJECTED", "FAILED", "CANCELED"];

describe("statusBadge", () => {
  it.each([
    ["QUEUED", "Queued", "neutral"],
    ["VALIDATING", "Validating", "working"],
    ["READY", "Ready", "ok"],
    ["PUBLISHED", "Published", "ok"],
    ["REJECTED", "Rejected", "bad"],
    ["FAILED", "Failed", "bad"],
    ["CANCELED", "Canceled", "muted"],
  ] as const)("%s -> %s (%s)", (status, label, tone) => {
    expect(statusBadge(status)).toEqual({ label, tone });
  });

  it("maps every status", () => {
    for (const s of ALL) expect(statusBadge(s)?.label).toBeTruthy();
  });

  it("recognises only known statuses", () => {
    expect(ALL.every(isRunStatus)).toBe(true);
    expect(isRunStatus("ARCHIVED")).toBe(false);
    expect(isRunStatus("toString")).toBe(false); // not fooled by Object.prototype
  });
});

describe("isCancelable / isSettled (mirror app/runs/states.py)", () => {
  it("allows cancel in every non-terminal status except PUBLISHING", () => {
    expect(ALL.filter(isCancelable)).toEqual(
      ["QUEUED", "PARSING", "GENERATING", "VALIDATING", "REPAIRING", "ESTIMATING", "READY"]);
  });

  it("settles at READY and the terminal statuses, where the event stream ends", () => {
    expect(ALL.filter(isSettled)).toEqual(["READY", "PUBLISHED", "REJECTED", "FAILED", "CANCELED"]);
  });
});

describe("formatElapsed", () => {
  it.each([[0, "0:00"], [65_000, "1:05"], [3_725_000, "1:02:05"], [-5_000, "0:00"], [59_999, "0:59"]])(
    "%d ms -> %s", (ms, text) => expect(formatElapsed(ms)).toBe(text));
});
