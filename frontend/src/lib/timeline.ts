import type { components } from "../api/schema";
import { formatMoney } from "./cost";
import { describePath, patchChange, patchSentence, stopReasonWords } from "./repairWords";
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

/** One run_events row as a timeline line. Pure: the time is formatted by the component.
 * `spec` (the run's current spec) only supplies component names for repair entries. */
export function formatEvent(event: RunEvent, spec?: Record<string, unknown> | null): TimelineEntry {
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
      const model = str(p, "model");
      const by = model === null ? "" : `Parsed by ${model}${p.fallback === true ? " (fallback)" : ""}. `;
      return { title: "Request parsed", detail: by + parts.join(", "), tone: "neutral" };
    }
    case "repair": {
      const path = str(p, "path");
      if (path === null) break;
      const check = str(p, "finding");
      const suffix = check ? ` (${check})` : "";
      const change = patchChange(path, p.from, p.to, spec);
      const attempt = `attempt ${num(p, "attempt")}`;
      const by = str(p, "by") === "llm" ? "by the LLM" : "by a rule";
      if (p.applied === true) {
        return { title: patchSentence(path, p.to, spec) + suffix, detail: `${change}, ${by}, ${attempt}`, tone: "ok" };
      }
      const { component, field } = describePath(path, spec);
      const why = str(p, "why") === "locked_by_user" ? "you stated this value, so it is your decision" : (str(p, "why") ?? "refused");
      return { title: `Kept your ${field} for ${component}${suffix}`, detail: `rule wanted ${change}; ${why} (${attempt})`, tone: "muted" };
    }
    case "repair_stopped":
      return {
        title: `Repair stopped: ${stopReasonWords(p.reason)}`,
        detail: `after attempt ${num(p, "attempt")}`,
        tone: "muted",
      };
    case "cost": {
      const source = str(p, "source");
      const total = str(p, "monthly_total");
      if (source === "infracost" && total !== null) {
        const cached = p.cached === true ? " (cached)" : "";
        return { title: `Estimated ${formatMoney(total, str(p, "currency") ?? "USD")}/month`,
                 detail: `Infracost, list prices${cached}`, tone: "ok" };
      }
      if (source === "unavailable") return { title: "Cost unavailable", detail: str(p, "message"), tone: "muted" };
      break;
    }
    case "cancel_requested":
      return { title: "Cancel requested", detail: `while ${statusLabel(str(p, "status"))}`, tone: "muted" };
    case "approved": {
      const n = num(p, "accepted");
      return { title: "Approved for a pull request",
               detail: n === 0 ? "no open findings" : `${plural(n, "finding")} accepted with a reason`, tone: "ok" };
    }
    case "published": {
      const n = num(p, "number");
      return { title: "Pull request opened", detail: `#${n} on ${str(p, "branch") ?? "its branch"}`, tone: "ok" };
    }
    case "publish_failed":
    case "publish_unavailable": // runs approved before Task 17
      return { title: "Pull request not created", detail: str(p, "message"), tone: "bad" };
    case "replay":
      return { title: "Replay mode: recorded responses",
               detail: "Recorded LLM and cost answers and a fake pull request; the sandbox checks are real.",
               tone: "muted" };
    case "recovered":
      return {
        title: "Recovered after a worker stopped",
        detail: `restarting ${statusLabel(str(p, "status"))} (recovery ${num(p, "recovery")})`,
        tone: "bad",
      };
  }
  // Unknown types, and known ones whose payload lacks what the entry needs.
  const raw = JSON.stringify(p);
  return { title: event.type, detail: raw.length > 200 ? raw.slice(0, 199) + "…" : raw, tone: "neutral" };
}
