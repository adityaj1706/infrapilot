import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { useParams } from "react-router";
import { type RunOut, api } from "../api/client";
import { AttemptSelect } from "../components/AttemptSelect";
import { CostView } from "../components/CostView";
import { FailurePanel } from "../components/FailurePanel";
import { FilesView } from "../components/FilesView";
import { FindingsView } from "../components/FindingsView";
import { SpecView } from "../components/SpecView";
import { StatusBadge } from "../components/StatusBadge";
import { Timeline } from "../components/Timeline";
import { groupFindings, tabLabel } from "../lib/findingGroups";
import { formatElapsed, isCancelable, isSettled } from "../lib/status";
import { useRunEvents } from "../lib/useRunEvents";

function useNow(ticking: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!ticking) return;
    const t = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(t);
  }, [ticking]);
  return now;
}

function Elapsed({ run }: { run: RunOut }) {
  const settled = isSettled(run.status);
  const now = useNow(!settled);
  // Once settled, updated_at is when it got there; until then, count live.
  const end = settled ? Date.parse(run.updated_at) : now;
  return <span className="tabular-nums text-sm text-slate-600">{formatElapsed(end - Date.parse(run.created_at))}</span>;
}

function CancelButton({ run }: { run: RunOut }) {
  const queryClient = useQueryClient();
  const cancel = useMutation({
    mutationFn: () => api.cancelRun(run.id),
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["run", run.id] }),
  });
  if (!isCancelable(run.status)) return null;
  if (run.cancel_requested) return <span className="text-sm text-slate-600">Cancel requested; stopping after this step…</span>;
  return (
    <span className="flex items-center gap-2">
      <button type="button" onClick={() => cancel.mutate()} disabled={cancel.isPending}
        className="rounded border border-red-400 px-3 py-1 text-sm text-red-700 hover:bg-red-50 disabled:opacity-40">
        Cancel
      </button>
      {cancel.error && <span className="text-sm text-red-700">{cancel.error.message}</span>}
    </span>
  );
}

function RunView({ runId }: { runId: string }) {
  const [tab, setTab] = useState<"spec" | "files" | "findings" | "cost">("spec");
  const [picked, setPicked] = useState<number | null>(null); // null: follow the latest attempt
  const run = useQuery({ queryKey: ["run", runId], queryFn: () => api.getRun(runId) });
  const { events, connection, retry } = useRunEvents(runId);
  const latest = run.data?.attempts.at(-1)?.attempt_no;
  // Asking for an explicit number keys the cache by attempt, so a new attempt refetches.
  const attempt = picked ?? latest;
  const files = useQuery({
    queryKey: ["files", runId, attempt],
    queryFn: () => api.getFiles(runId, attempt),
    enabled: attempt !== undefined,
  });
  const findings = useQuery({
    queryKey: ["findings", runId, attempt],
    queryFn: () => api.getFindings(runId, attempt),
    enabled: attempt !== undefined,
  });

  if (run.isPending) return <p className="text-sm text-slate-500">Loading run…</p>;
  if (run.error) return <p className="text-sm text-red-700">{run.error.message}</p>;
  const r = run.data;
  // Only the settled run's last attempt is final: earlier auto_fix findings were sent to repair.
  const final = isSettled(r.status) && findings.data?.attempt === latest;
  const groups = findings.data ? groupFindings(findings.data, final) : undefined;
  const label = { spec: "Spec", files: `Files${files.data?.files.length ? ` (${files.data.files.length})` : ""}`,
                  findings: tabLabel(groups), cost: "Cost" };

  return (
    <div className="space-y-4">
      <header className="space-y-2 rounded border border-slate-200 bg-white p-4">
        <div className="flex flex-wrap items-center gap-3">
          <StatusBadge status={r.status} />
          <Elapsed run={r} />
          {connection === "reconnecting" && (
            <span className="rounded bg-amber-100 px-2 py-0.5 text-xs text-amber-900">Reconnecting…</span>
          )}
          {connection === "failed" && (
            <span className="flex items-center gap-2 rounded bg-red-100 px-2 py-0.5 text-xs text-red-900">
              Live updates stopped.
              <button type="button" className="underline" onClick={retry}>Retry</button>
            </span>
          )}
          <span className="ml-auto"><CancelButton run={r} /></span>
        </div>
        <p className="whitespace-pre-wrap font-mono text-sm">{r.prompt}</p>
      </header>

      <div className="grid gap-4 md:grid-cols-[18rem_1fr]">
        <aside className="rounded border border-slate-200 bg-white p-4">
          <h2 className="mb-3 text-sm font-semibold uppercase tracking-wide text-slate-500">Timeline</h2>
          <Timeline events={events} spec={r.spec} />
        </aside>
        <main className="min-w-0 space-y-4">
          <FailurePanel run={r} />
          <div className="rounded border border-slate-200 bg-white">
            <nav className="flex border-b border-slate-200 text-sm">
              {(["spec", "files", "findings", "cost"] as const).map((t) => (
                <button key={t} type="button" onClick={() => setTab(t)}
                  className={`px-4 py-2 ${tab === t ? "border-b-2 border-slate-900 font-medium" : "text-slate-500"}`}>
                  {label[t]}
                </button>
              ))}
              {(tab === "files" || tab === "findings") && (
                <span className="ml-auto self-center pr-3"><AttemptSelect run={r} value={picked} onChange={setPicked} /></span>
              )}
            </nav>
            <div className="p-4">
              {tab === "spec" && <SpecView run={r} />}
              {tab === "files" && (
                files.error ? <p className="text-sm text-red-700">{files.error.message}</p> : <FilesView files={files.data} />
              )}
              {tab === "findings" && (
                findings.error ? <p className="text-sm text-red-700">{findings.error.message}</p>
                  : !findings.data || !groups ? <p className="text-sm text-slate-500">No findings yet: they appear after VALIDATING.</p>
                  : <FindingsView groups={groups} validated={findings.data.validated} spec={r.spec} final={final} />
              )}
              {tab === "cost" && <CostView run={r} />}
            </div>
          </div>
        </main>
      </div>
    </div>
  );
}

export function RunPage() {
  const { id = "" } = useParams();
  // key: a different run gets fresh state (events, tab, stream).
  return <RunView key={id} runId={id} />;
}
