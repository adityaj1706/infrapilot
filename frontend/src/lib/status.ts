import type { components } from "../api/schema";

export type RunStatus = components["schemas"]["RunStatus"];
export type Tone = "neutral" | "working" | "ok" | "bad" | "muted";

/** Record<RunStatus, ...>: a status added to the backend fails the typecheck until mapped here. */
const BADGES: Record<RunStatus, { label: string; tone: Tone }> = {
  QUEUED: { label: "Queued", tone: "neutral" },
  PARSING: { label: "Parsing", tone: "working" },
  GENERATING: { label: "Generating", tone: "working" },
  VALIDATING: { label: "Validating", tone: "working" },
  REPAIRING: { label: "Repairing", tone: "working" },
  ESTIMATING: { label: "Estimating", tone: "working" },
  READY: { label: "Ready", tone: "ok" },
  PUBLISHING: { label: "Publishing", tone: "working" },
  PUBLISHED: { label: "Published", tone: "ok" },
  REJECTED: { label: "Rejected", tone: "bad" },
  FAILED: { label: "Failed", tone: "bad" },
  CANCELED: { label: "Canceled", tone: "muted" },
};

// Mirrors backend/app/runs/states.py (TERMINAL, and _CANCELABLE = not terminal, not PUBLISHING).
const TERMINAL: ReadonlySet<RunStatus> = new Set(["PUBLISHED", "REJECTED", "FAILED", "CANCELED"]);

/** True for a status this frontend knows; a newer backend may send others. */
export function isRunStatus(s: string): s is RunStatus {
  return Object.hasOwn(BADGES, s);
}

export function statusBadge(status: RunStatus): { label: string; tone: Tone } {
  return BADGES[status];
}

export function isTerminal(status: RunStatus): boolean {
  return TERMINAL.has(status);
}

/** No more progress without the user: the event stream ends here (READY or terminal). */
export function isSettled(status: RunStatus): boolean {
  return status === "READY" || TERMINAL.has(status);
}

export function isCancelable(status: RunStatus): boolean {
  return !TERMINAL.has(status) && status !== "PUBLISHING";
}

/** 65_000 -> "1:05"; 3_725_000 -> "1:02:05". Negative input (clock skew) shows 0:00. */
export function formatElapsed(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = String(total % 60).padStart(2, "0");
  return h > 0 ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
}
