import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link, useParams } from "react-router";
import { type RunOut, api } from "../api/client";
import { AttemptSelect } from "../components/AttemptSelect";
import { CostView } from "../components/CostView";
import { FailurePanel } from "../components/FailurePanel";
import { FilesView } from "../components/FilesView";
import { FindingsView, type Review } from "../components/FindingsView";
import { SpecView } from "../components/SpecView";
import { StatusBadge } from "../components/StatusBadge";
import { Timeline } from "../components/Timeline";
import {
  type Reasons, approvalState, blockersOf, effectiveReasons, explainApproveError, toAcceptances,
} from "../lib/approval";
import { type FindingGroups, groupFindings, tabLabel } from "../lib/findingGroups";
import { prLink, publishProblem } from "../lib/publish";
import { formatElapsed, isCancelable, isSettled } from "../lib/status";
import { isNotFound } from "../lib/errors";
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

/** Footer after publishing: the pull request link. */
function PublishedBar({ run }: { run: RunOut }) {
  const pr = prLink(run);
  if (!pr) return null;
  return (
    <footer className="sticky bottom-0 rounded border border-emerald-300 bg-emerald-50 p-3 text-sm text-emerald-950 shadow">
      Pull request opened:{" "}
      <a className="font-medium underline" href={pr.url} target="_blank" rel="noreferrer noopener">
        #{pr.number}
      </a>{" "}
      on branch <code className="font-mono">{pr.branch}</code>
      {run.replay && <span className="ml-2 font-medium">(replay mode: not a real pull request)</span>}
    </footer>
  );
}

/** Footer: "Create pull request", enabled only in READY with a reason for every blocker. */
function ApproveBar({ run, groups, reasons, onApproved }: {
  run: RunOut; groups: FindingGroups | undefined; reasons: Reasons; onApproved: () => void;
}) {
  const queryClient = useQueryClient();
  const blockers = groups ? blockersOf(groups) : [];
  const approve = useMutation({
    mutationFn: () => api.approveRun(run.id, toAcceptances(blockers, reasons)),
    onSuccess: onApproved,
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["run", run.id] }),
  });
  if (run.status !== "READY" && run.status !== "PUBLISHING") return null;
  const state = approvalState(run.status, blockers, reasons);
  const problem = approve.error ? explainApproveError(approve.error) : null;
  const bounced = publishProblem(run);
  return (
    <footer className="sticky bottom-0 space-y-2 rounded border border-slate-300 bg-white p-3 shadow">
      {bounced && (
        <div className="rounded bg-amber-50 p-2 text-sm text-amber-900" role="status">
          <p>The pull request was not created. {bounced.message} Your reasons are kept.</p>
          {bounced.detail && (
            // Collapsed by default; React renders the text as plain text (never HTML).
            <details className="mt-1 text-xs text-amber-800">
              <summary className="cursor-pointer select-none">Details</summary>
              <p className="mt-1 whitespace-pre-wrap break-words font-mono">{bounced.detail}</p>
            </details>
          )}
        </div>
      )}
      {problem && (
        <div className="rounded bg-red-50 p-2 text-sm text-red-900" role="alert">
          <p>{problem.message}</p>
          {problem.items.length > 0 && <ul className="mt-1 list-disc pl-5">{problem.items.map((i) => <li key={i}>{i}</li>)}</ul>}
          {problem.activeRunId && (
            <p className="mt-1"><Link className="underline" to={`/runs/${problem.activeRunId}`}>Open the active run</Link></p>
          )}
        </div>
      )}
      <div className="flex flex-wrap items-center gap-3">
        <button type="button" onClick={() => approve.mutate()}
          disabled={!groups || !state.canApprove || approve.isPending}
          className="rounded bg-slate-900 px-4 py-2 text-sm font-medium text-white disabled:opacity-40">
          {run.status === "PUBLISHING" ? "Creating pull request…" : "Create pull request"}
        </button>
        <span className="text-sm text-slate-600">
          {run.status === "PUBLISHING" ? "Publishing; this page updates by itself."
            : !groups ? "Loading findings…"
            : state.total === 0 ? "No open findings: ready to publish."
            : `${state.ready} of ${state.total} open finding${state.total === 1 ? "" : "s"} have a reason.`}
        </span>
      </div>
    </footer>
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
  // The gate is always the latest attempt, whichever one the tabs show (same cache when not picked).
  const latestFindings = useQuery({
    queryKey: ["findings", runId, latest],
    queryFn: () => api.getFindings(runId, latest),
    enabled: latest !== undefined,
  });
  const [typed, setTyped] = useState<Reasons>({});

  if (run.isPending) return <p className="text-sm text-slate-500">Loading run…</p>;
  // Deleted with its project (or never existed). The query does not retry a 4xx, and a
  // deleted run's event stream ends by itself, so nothing keeps polling.
  if (isNotFound(run.error)) {
    return (
      <div className="rounded border border-slate-300 bg-white p-4 text-sm" role="status">
        <p className="font-medium">This run no longer exists.</p>
        <p className="mt-1 text-slate-600">Its project may have been deleted. <Link className="underline" to="/">Back to projects</Link></p>
      </div>
    );
  }
  if (run.error) return <p className="text-sm text-red-700">{run.error.message}</p>;
  const r = run.data;
  // Only the settled run's last attempt is final: earlier auto_fix findings were sent to repair.
  const final = isSettled(r.status) && findings.data?.attempt === latest;
  const groups = findings.data ? groupFindings(findings.data, final) : undefined;
  const reviewGroups = r.status === "READY" || r.status === "PUBLISHING"
    ? (latestFindings.data && latestFindings.data.attempt === latest ? groupFindings(latestFindings.data, true) : undefined)
    : undefined;
  const reasons = effectiveReasons(typed, r.accepted_findings, latest);
  const review: Review | null = r.status === "READY" && final
    ? { reasons, setReason: (key, text) => setTyped((prev) => ({ ...prev, [key]: text })) }
    : null;
  const label = { spec: "Spec", files: `Files${files.data?.files.length ? ` (${files.data.files.length})` : ""}`,
                  findings: tabLabel(groups), cost: "Cost" };

  return (
    <div className="space-y-4">
      {r.replay && (
        <div className="rounded border-2 border-dashed border-violet-500 bg-violet-50 p-2 text-sm text-violet-950" role="status">
          <span className="font-semibold">Replay mode: recorded responses.</span>{" "}
          The parse, cost estimate and pull request are recorded or fake; the sandbox checks are real.
        </div>
      )}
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
        {r.parent_run_id && (
          <p className="text-xs text-slate-600">
            Retry of <Link className="underline" to={`/runs/${r.parent_run_id}`}>run {r.parent_run_id.slice(0, 8)}</Link>
          </p>
        )}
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
                  : <FindingsView groups={groups} validated={findings.data.validated} spec={r.spec} final={final} review={review} />
              )}
              {tab === "cost" && <CostView run={r} />}
            </div>
          </div>
          {/* The SSE stream ended at READY: open a new one to follow PUBLISHING. */}
          <ApproveBar run={r} groups={reviewGroups} reasons={reasons} onApproved={retry} />
          <PublishedBar run={r} />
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
