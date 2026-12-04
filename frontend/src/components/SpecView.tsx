import type { RunOut } from "../api/client";
import { show } from "../lib/repairWords";
import { groupSpec, repairsByPath, type SpecField, type Tag } from "../lib/specTags";

function TagPill({ tag }: { tag: Tag }) {
  if (tag === "repaired") {
    return <span className="inline-block rounded bg-emerald-600 px-1.5 py-0.5 text-xs font-semibold text-white">Changed by repair</span>;
  }
  return tag === "asked" ? (
    <span className="inline-block rounded bg-indigo-600 px-1.5 py-0.5 text-xs font-semibold text-white">You asked</span>
  ) : (
    <span className="inline-block rounded border border-dashed border-amber-500 px-1.5 py-0.5 text-xs text-amber-800">Assumed</span>
  );
}

const ROW: Record<Tag, string> = { repaired: "bg-emerald-50/70", asked: "bg-indigo-50/60", assumed: "" };

function RepairNote({ field }: { field: SpecField }) {
  if (!field.repair) return null;
  const r = field.repair;
  return (
    <span className="block font-sans text-xs text-emerald-900">
      was {show(r.from)}, now {show(r.to)}{r.finding ? `, because of ${r.finding}` : ""} (attempt {r.attempt})
      {field.conflict && <span className="ml-1 font-semibold text-red-700">but you asked for this value</span>}
    </span>
  );
}

interface Unsupported { request: string; reason: string }

function stringList(v: unknown): string[] {
  return Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : [];
}

function unsupportedList(v: unknown): Unsupported[] {
  if (!Array.isArray(v)) return [];
  return v.filter((x): x is Unsupported =>
    typeof x === "object" && x !== null && typeof x.request === "string" && typeof x.reason === "string");
}

export function SpecView({ run }: { run: RunOut }) {
  if (!run.spec) return <p className="text-sm text-slate-500">No spec yet: the request has not been parsed.</p>;
  const groups = groupSpec(run.spec, run.explicit_paths, repairsByPath(run.repairs));
  const assumptions = stringList(run.spec.assumptions);
  const unsupported = unsupportedList(run.spec.unsupported);
  const fields = groups.flatMap((g) => g.fields);
  const asked = fields.filter((f) => f.tag === "asked").length;
  const conflicts = fields.filter((f) => f.conflict);

  return (
    <div className="space-y-5">
      {unsupported.length > 0 && (
        <section className="rounded border border-red-300 bg-red-50 p-3">
          <h3 className="text-sm font-semibold text-red-900">Not supported (left out)</h3>
          <ul className="mt-1 list-disc pl-5 text-sm text-red-900">
            {unsupported.map((u, i) => <li key={i}><span className="font-medium">{u.request}</span>: {u.reason}</li>)}
          </ul>
        </section>
      )}
      {assumptions.length > 0 && (
        <section className="rounded border border-amber-300 bg-amber-50 p-3">
          <h3 className="text-sm font-semibold text-amber-900">Assumptions the model made</h3>
          <ul className="mt-1 list-disc pl-5 text-sm text-amber-900">
            {assumptions.map((a, i) => <li key={i}>{a}</li>)}
          </ul>
        </section>
      )}
      {conflicts.length > 0 && (
        <section role="alert" className="rounded border-2 border-red-500 bg-red-50 p-3 text-sm text-red-900">
          <h3 className="font-semibold">Warning: a repair changed a value you asked for</h3>
          <p>This should be impossible (the requirement lock forbids it). Check these fields before approving:{" "}
            <span className="font-mono text-xs">{conflicts.map((f) => f.pointer).join(", ")}</span></p>
        </section>
      )}
      <section className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded border border-slate-200 bg-white p-3 text-sm">
        <span><TagPill tag="repaired" /> changed by an automatic repair</span>
        <span><TagPill tag="asked" /> stated in your request, so repairs may not change it</span>
        <span><TagPill tag="assumed" /> chosen for you: check it</span>
        <span className="ml-auto text-slate-600">{asked} of {fields.length} values come from your request</span>
      </section>
      {groups.map((g) => (
        <section key={g.pointer || "project"}>
          <h3 className="mb-1 text-sm font-semibold">{g.title}</h3>
          <table className="w-full table-fixed border-collapse text-sm">
            <tbody>
              {g.fields.map((f) => (
                <tr key={f.pointer} className={`border-t border-slate-200 ${ROW[f.tag]} ${f.conflict ? "outline outline-2 outline-red-500" : ""}`}>
                  <td className="w-1/3 py-1 pr-2 font-mono text-xs text-slate-600" title={f.pointer}>{f.label}</td>
                  <td className="py-1 pr-2 font-mono text-xs break-all">{f.value}<RepairNote field={f} /></td>
                  <td className="w-36 py-1 text-right"><TagPill tag={f.tag} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      ))}
    </div>
  );
}
