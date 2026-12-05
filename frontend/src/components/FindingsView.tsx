import type { ReactNode } from "react";
import type { RunOut } from "../api/client";
import {
  type Finding, type FindingGroups, type FixedFinding, type GoneFinding, blockerCount, decisionWhy, ruleReason,
} from "../lib/findingGroups";
import { MAX_REASON_CHARS, type Reasons, findingKey, reasonError } from "../lib/approval";
import { patchChange, patchSentence } from "../lib/repairWords";

/** Present on the final attempt of a READY run: each blocker gets a reason box. */
export interface Review {
  reasons: Reasons;
  setReason: (key: string, text: string) => void;
}

function ReasonBox({ f, review }: { f: Finding; review: Review }) {
  const key = findingKey(f);
  const value = review.reasons[key] ?? "";
  const problem = reasonError(value);
  const id = `reason-${key.replace(/[^A-Za-z0-9_-]/g, "_")}`;
  return (
    <div className="mt-2">
      <label htmlFor={id} className="text-xs font-semibold">Why you accept this finding</label>
      <textarea id={id} rows={2} value={value} onChange={(e) => review.setReason(key, e.target.value)}
        placeholder="e.g. Public by design: the site serves static marketing pages."
        className={`mt-1 block w-full rounded border p-1.5 text-sm ${problem && value.trim() ? "border-red-400" : "border-slate-300"}`} />
      <p className={`text-xs ${problem ? "text-slate-600" : "text-emerald-800"}`}>
        {problem ?? "Reason recorded; it goes into the pull request."}{" "}
        <span className="tabular-nums">({value.trim().length}/{MAX_REASON_CHARS})</span>
      </p>
    </div>
  );
}

const SEVERITY: Record<Finding["severity"], string> = {
  high: "bg-red-100 text-red-900", medium: "bg-amber-100 text-amber-900", low: "bg-slate-100 text-slate-700",
};

function Severity({ s }: { s: Finding["severity"] }) {
  return <span className={`rounded px-1.5 py-0.5 text-xs font-medium ${SEVERITY[s]}`}>{s}</span>;
}

function Head({ f }: { f: Finding }) {
  return (
    <div className="flex flex-wrap items-baseline gap-2">
      <Severity s={f.severity} />
      <span className="font-mono text-xs font-semibold">{f.check_id}</span>
      <span className="font-mono text-xs text-slate-600">{f.resource}</span>
    </div>
  );
}

function Section({ title, count, tone, children, note }: {
  title: string; count: number; tone: string; children: ReactNode; note?: ReactNode;
}) {
  return (
    <section className={`rounded border p-3 ${tone}`}>
      <h3 className="text-sm font-semibold">{title} ({count})</h3>
      {note}
      {count === 0 ? <p className="mt-1 text-sm text-slate-500">None.</p> : <ul className="mt-2 space-y-2">{children}</ul>}
    </section>
  );
}

function DecisionItem({ f, review }: { f: Finding; review: Review | null }) {
  const why = decisionWhy(f);
  return (
    <li className="rounded bg-white p-2">
      <Head f={f} />
      <p className="mt-1 text-sm">{f.message}</p>
      <p className="text-xs text-slate-600">Rule: {ruleReason(f)}</p>
      <p className="mt-1 text-xs"><span className="font-semibold">Why it is your decision: {why.label}.</span> {why.detail}</p>
      {review && <ReasonBox f={f} review={review} />}
    </li>
  );
}

function FixedItem({ x, spec }: { x: FixedFinding; spec: RunOut["spec"] }) {
  return (
    <li className="rounded bg-white p-2">
      <Head f={x.finding} />
      <p className="mt-1 text-sm">{x.finding.message}</p>
      <p className="text-xs text-emerald-900">
        {patchSentence(x.patch.path, x.patch.to_value, spec)}:{" "}
        <span className="font-mono">{patchChange(x.patch.path, x.patch.from_value, x.patch.to_value, spec)}</span>
        {" "}(by {x.patch.by === "llm" ? "the LLM" : "a rule"}), fixed in attempt {x.fixed_in_attempt}
      </p>
    </li>
  );
}

function GoneItem({ x }: { x: GoneFinding }) {
  return (
    <li className="rounded bg-white p-2">
      <Head f={x.finding} />
      <p className="mt-1 text-sm">{x.finding.message}</p>
      <p className="text-xs text-slate-600">
        Not reported in attempt {x.gone_in_attempt} (last seen in attempt {x.last_seen_attempt}). No repair
        patch targeted it, so it is not counted as fixed.
      </p>
    </li>
  );
}

function PlainItem({ f, review = null }: { f: Finding; review?: Review | null }) {
  return (
    <li className="rounded bg-white p-2">
      <Head f={f} />
      <p className="mt-1 text-sm">{f.message}</p>
      <p className="text-xs text-slate-600">{ruleReason(f)}</p>
      {review && <ReasonBox f={f} review={review} />}
    </li>
  );
}

export function FindingsView({ groups, validated, spec, final, review }: {
  groups: FindingGroups; validated: boolean; spec: RunOut["spec"]; final: boolean; review: Review | null;
}) {
  const blockers = blockerCount(groups);
  return (
    <div className="space-y-4">
      {!validated && (
        <p className="rounded bg-slate-100 p-2 text-sm text-slate-700">
          This attempt's security scan did not complete (still running, or Terraform or Checkov failed), so nothing is shown as fixed or gone.
        </p>
      )}
      {final && blockers > 0 && (
        <p className="rounded bg-amber-50 p-2 text-sm text-amber-900">
          {blockers} finding{blockers === 1 ? "" : "s"} must be accepted with a written reason before a pull request
          can be created.
        </p>
      )}
      <Section title="Needs your decision" count={groups.decision.length} tone="border-amber-300 bg-amber-50"
        note={<p className="text-xs text-amber-900">
          {review ? "Accept each one with a reason, or change your request and run again." : "You accept these with a reason when the run is READY."}
        </p>}>
        {groups.decision.map((f) => <DecisionItem key={`${f.tool}:${f.check_id}:${f.resource}`} f={f} review={review} />)}
      </Section>
      <Section title="Fixed automatically" count={groups.fixed.length} tone="border-emerald-300 bg-emerald-50">
        {groups.fixed.map((x) => <FixedItem key={`${x.finding.tool}:${x.finding.check_id}:${x.finding.resource}`} x={x} spec={spec} />)}
      </Section>
      {groups.noLongerReported.length > 0 && (
        <Section title="No longer reported" count={groups.noLongerReported.length} tone="border-slate-300 bg-slate-50"
          note={<p className="text-xs text-slate-600">These disappeared without a repair aimed at them: a side effect, not a fix.</p>}>
          {groups.noLongerReported.map((x) => <GoneItem key={`${x.finding.tool}:${x.finding.check_id}:${x.finding.resource}`} x={x} />)}
        </Section>
      )}
      <Section title="Unclassified (no rule for this check)" count={groups.unclassified.length} tone="border-red-300 bg-red-50"
        note={<p className="text-xs text-red-900">No rule covers these checks, so nothing was repaired. They count as open at approval.</p>}>
        {groups.unclassified.map((f) => <PlainItem key={`${f.tool}:${f.check_id}:${f.resource}`} f={f} review={review} />)}
      </Section>
      {groups.repairing.length > 0 && (
        <Section title="Sent to automatic repair" count={groups.repairing.length} tone="border-blue-200 bg-blue-50">
          {groups.repairing.map((f) => <PlainItem key={`${f.tool}:${f.check_id}:${f.resource}`} f={f} />)}
        </Section>
      )}
      {groups.internal.length > 0 && (
        <Section title="Template errors" count={groups.internal.length} tone="border-red-400 bg-red-50">
          {groups.internal.map((f) => <PlainItem key={`${f.tool}:${f.check_id}:${f.resource}`} f={f} review={review} />)}
        </Section>
      )}
      <details className="rounded border border-slate-200 bg-white p-3">
        <summary className="cursor-pointer text-sm font-semibold">Accepted defaults ({groups.baseline.length})</summary>
        <ul className="mt-2 space-y-2">
          {groups.baseline.map((f) => <PlainItem key={`${f.tool}:${f.check_id}:${f.resource}`} f={f} />)}
        </ul>
      </details>
    </div>
  );
}
