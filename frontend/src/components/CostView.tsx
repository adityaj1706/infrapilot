import type { RunOut } from "../api/client";
import { costView } from "../lib/cost";

export function CostView({ run }: { run: RunOut }) {
  const v = costView(run);
  if (v.kind === "pending") return <p className="text-sm text-slate-500">{v.text}</p>;
  if (v.kind === "unavailable") {
    return (
      <div className="space-y-1">
        <p className="font-medium text-slate-700">{v.label}</p>
        <p className="text-sm text-slate-600">{v.why}</p>
        {v.detail && <p className="whitespace-pre-wrap font-mono text-xs text-slate-500">{v.detail}</p>}
        <p className="text-sm text-slate-500">The run is unaffected: cost never blocks a run.</p>
      </div>
    );
  }
  return (
    <div className="space-y-3">
      <div>
        <p className="text-2xl font-semibold tabular-nums">{v.total}<span className="text-base font-normal text-slate-500"> / month</span></p>
        <p className="text-sm text-slate-600">{v.label}</p>
      </div>
      <table className="w-full text-sm">
        <thead>
          <tr className="border-b border-slate-200 text-left text-xs uppercase tracking-wide text-slate-500">
            <th className="py-1 pr-3 font-medium">Resource</th>
            <th className="py-1 pr-3 text-right font-medium">Monthly</th>
            <th className="py-1 font-medium">Note</th>
          </tr>
        </thead>
        <tbody>
          {v.rows.map((r) => (
            <tr key={r.name} className="border-b border-slate-100">
              <td className="py-1 pr-3 font-mono text-xs">{r.name}</td>
              <td className="py-1 pr-3 text-right tabular-nums">{r.monthly}</td>
              <td className="py-1 text-xs text-slate-500">{r.note}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="text-xs text-slate-500">
        {v.free} more resources have no charge of their own (network, IAM, security groups, …).
        {v.unsupported.length > 0 && ` Not priced by Infracost: ${v.unsupported.join(", ")}.`}
        {` Priced ${new Date(v.estimatedAt).toLocaleString()}.`}
      </p>
    </div>
  );
}
