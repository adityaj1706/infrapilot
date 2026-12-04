import type { components } from "../api/schema";
import { type RunStatus, isSettled } from "./status";

type Schemas = components["schemas"];
export type CostEstimate = Schemas["CostEstimate"];
export type CostUnavailable = Schemas["CostUnavailable"];

/** Shown with every estimate (blueprint 11). */
export const ESTIMATE_LABEL = "Infracost estimate, list prices, excludes usage-based charges";
export const UNAVAILABLE_LABEL = "Cost unavailable";

export interface CostRow {
  name: string;
  type: string;
  monthly: string; // "$35.04", or "usage only" when nothing is fixed
  note: string | null;
}

export type CostViewModel =
  | { kind: "pending"; text: string }
  | { kind: "unavailable"; label: string; why: string; detail: string | null }
  | { kind: "estimate"; label: string; total: string; rows: CostRow[]; free: number; unsupported: string[];
      estimatedAt: string };

/** "58.95" in USD -> "$58.95". Amounts come as decimal strings; display needs only cents. */
export function formatMoney(amount: string, currency: string): string {
  const n = Number(amount);
  if (!Number.isFinite(n)) return `${amount} ${currency}`;
  try {
    return new Intl.NumberFormat("en-US", { style: "currency", currency }).format(n);
  } catch {
    return `${n.toFixed(2)} ${currency}`; // an unknown currency code
  }
}

const WHY: Record<CostUnavailable["reason"], string> = {
  no_api_key: "No Infracost key is set (INFRACOST_API_KEY in the worker's environment).",
  timeout: "Infracost did not answer in time.",
  error: "Infracost could not price these files.",
};

function rowNote(r: Schemas["CostResource"]): string | null {
  const notes = [];
  if (r.usage_based) notes.push("plus usage-based charges");
  if (r.price_not_found) notes.push("some prices not found");
  return notes.length ? notes.join("; ") : null;
}

/** What the Cost tab shows for a run. Pure, so every state is testable. */
export function costView(run: { status: RunStatus; cost: CostEstimate | CostUnavailable | null;
                                 cost_source: string | null }): CostViewModel {
  const c = run.cost;
  if (c === null) {
    // Runs estimated by the pre-Task 15 stub have cost_source "unavailable" and no reason.
    if (run.cost_source === "unavailable") {
      return { kind: "unavailable", label: UNAVAILABLE_LABEL, why: "No reason was recorded.", detail: null };
    }
    return isSettled(run.status)
      ? { kind: "pending", text: "No estimate: the run ended before ESTIMATING." }
      : { kind: "pending", text: "The estimate appears after the files are validated." };
  }
  if (c.source === "unavailable") {
    return { kind: "unavailable", label: UNAVAILABLE_LABEL, why: WHY[c.reason] ?? c.reason,
             detail: c.reason === "no_api_key" ? null : c.message };
  }
  return {
    kind: "estimate",
    label: ESTIMATE_LABEL,
    total: formatMoney(c.monthly_total, c.currency),
    rows: c.resources.map((r) => ({
      name: r.name, type: r.type,
      monthly: r.monthly_cost === null ? "usage only" : formatMoney(r.monthly_cost, c.currency),
      note: rowNote(r),
    })),
    free: c.free_resources,
    unsupported: Object.entries(c.unsupported).map(([type, n]) => `${type} (${n})`),
    estimatedAt: c.estimated_at,
  };
}
