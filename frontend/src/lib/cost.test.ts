import { describe, expect, it } from "vitest";
import type { components } from "../api/schema";
import { type CostEstimate, ESTIMATE_LABEL, UNAVAILABLE_LABEL, costView, formatMoney } from "./cost";

const DB: components["schemas"]["CostResource"] = {
  name: "aws_db_instance.orders", type: "aws_db_instance", monthly_cost: "58.95", usage_based: true, price_not_found: false,
};

const ESTIMATE: CostEstimate = {
  source: "infracost",
  currency: "USD",
  monthly_total: "58.95",
  resources: [
    DB,
    { name: "aws_s3_bucket.uploads", type: "aws_s3_bucket", monthly_cost: null, usage_based: true, price_not_found: false },
  ],
  free_resources: 18,
  unsupported: {},
  files_hash: "h",
  infracost_version: "v0.10.54",
  estimated_at: "2026-12-04T10:00:00Z",
};

describe("formatMoney", () => {
  it.each([
    ["58.95", "USD", "$58.95"],
    ["122.8221", "USD", "$122.82"],
    ["0", "USD", "$0.00"],
    ["1234.5", "USD", "$1,234.50"],
    ["10", "EUR", "€10.00"],
  ])("%s %s -> %s", (amount, currency, want) => {
    expect(formatMoney(amount, currency)).toBe(want);
  });

  it("keeps a value it cannot read rather than showing NaN", () => {
    expect(formatMoney("lots", "USD")).toBe("lots USD");
  });

  it("falls back for an unknown currency code", () => {
    expect(formatMoney("5", "ZZZZ")).toBe("5.00 ZZZZ");
  });
});

describe("costView", () => {
  it("shows the estimate with the required label, total and per-resource rows", () => {
    const v = costView({ status: "READY", cost: ESTIMATE, cost_source: "infracost" });
    expect(v.kind).toBe("estimate");
    if (v.kind !== "estimate") return;
    expect(v.label).toBe(ESTIMATE_LABEL);
    expect(v.total).toBe("$58.95");
    expect(v.rows).toEqual([
      { name: "aws_db_instance.orders", type: "aws_db_instance", monthly: "$58.95", note: "plus usage-based charges" },
      { name: "aws_s3_bucket.uploads", type: "aws_s3_bucket", monthly: "usage only", note: "plus usage-based charges" },
    ]);
    expect(v.free).toBe(18);
    expect(v.unsupported).toEqual([]);
  });

  it("flags missing prices and lists unsupported types", () => {
    const cost = { ...ESTIMATE, unsupported: { aws_thing: 2 },
      resources: [{ ...DB, usage_based: false, price_not_found: true }] };
    const v = costView({ status: "READY", cost, cost_source: "infracost" });
    if (v.kind !== "estimate") throw new Error(v.kind);
    expect(v.rows.map((r) => r.note)).toEqual(["some prices not found"]);
    expect(v.unsupported).toEqual(["aws_thing (2)"]);
  });

  it.each([
    ["no_api_key", "No Infracost key is set (INFRACOST_API_KEY in the worker's environment).", null],
    ["timeout", "Infracost did not answer in time.", "Infracost did not finish within 60 s"],
    ["error", "Infracost could not price these files.", "Infracost did not finish within 60 s"],
  ] as const)("shows 'Cost unavailable' for %s", (reason, why, detail) => {
    const v = costView({ status: "READY", cost_source: "unavailable",
      cost: { source: "unavailable", reason, message: "Infracost did not finish within 60 s" } });
    expect(v).toEqual({ kind: "unavailable", label: UNAVAILABLE_LABEL, why, detail });
  });

  it("treats a stub-era run (no cost, source unavailable) as unavailable", () => {
    expect(costView({ status: "READY", cost: null, cost_source: "unavailable" }).kind).toBe("unavailable");
  });

  it("waits while the run is working and says why there is none once it stopped", () => {
    expect(costView({ status: "VALIDATING", cost: null, cost_source: null })).toEqual(
      { kind: "pending", text: "The estimate appears after the files are validated." });
    expect(costView({ status: "FAILED", cost: null, cost_source: null })).toEqual(
      { kind: "pending", text: "No estimate: the run ended before ESTIMATING." });
  });
});
