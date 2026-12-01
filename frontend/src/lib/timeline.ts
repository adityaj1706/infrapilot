import type { components } from "../api/schema";
import { type Tone, isRunStatus, statusBadge } from "./status";

export type RunEvent = components["schemas"]["RunEventOut"];

export interface TimelineEntry {
  title: string;
  detail: string | null;
  tone: Tone;
}

type Payload = RunEvent["payload"];

function str(p: Payload, key: string): string | null {
  const v = p[key];
  return typeof v === "string" ? v : null;
}

function num(p: Payload, key: string): number {
  const v = p[key];
  return typeof v === "number" ? v : 0;
}

function plural(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

function statusLabel(s: string | null): string {
  if (s === null) return "?";
  return isRunStatus(s) ? statusBadge(s).label : s; // an unknown status shows its raw name
}

/** One run_events row as a timeline line. Pure: the time is formatted by the component. */
export function formatEvent(event: RunEvent): TimelineEntry {
  const p = event.payload;
  switch (event.type) {
    case "created":
      return { title: "Queued", detail: "Run created", tone: "neutral" };
    case "status": {
      const to = str(p, "to");
      const err = p.error;
      let detail: string | null = null;
      if (typeof err === "object" && err !== null && !Array.isArray(err)) {
        const e = err as Payload;
        detail = [str(e, "class"), str(e, "message")].filter(Boolean).join(": ") || null;
      }
      const tone = to !== null && isRunStatus(to) ? statusBadge(to).tone : "neutral";
      return { title: `${statusLabel(str(p, "from"))} → ${statusLabel(to)}`, detail, tone };
    }
    case "parsed": {
      const parts = [
        plural(num(p, "buckets"), "bucket"),
        plural(num(p, "databases"), "database"),
        plural(num(p, "services"), "service"),
        plural(num(p, "assumptions"), "assumption"),
        `${num(p, "unsupported")} unsupported`,
      ];
      return { title: "Request parsed", detail: parts.join(", "), tone: "neutral" };
    }
    case "cancel_requested":
      return { title: "Cancel requested", detail: `while ${statusLabel(str(p, "status"))}`, tone: "muted" };
    case "recovered":
      return {
        title: "Recovered after a worker stopped",
        detail: `restarting ${statusLabel(str(p, "status"))} (recovery ${num(p, "recovery")})`,
        tone: "bad",
      };
    default: {
      const raw = JSON.stringify(p);
      return { title: event.type, detail: raw.length > 200 ? raw.slice(0, 199) + "…" : raw, tone: "neutral" };
    }
  }
}
