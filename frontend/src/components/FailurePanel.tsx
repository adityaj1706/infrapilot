import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import { type RunOut, api } from "../api/client";

function errorField(run: RunOut, key: string): string | null {
  const v = run.error?.[key];
  return typeof v === "string" ? v : null;
}

/** A new run with the same prompt, linked to this one (parent_run_id). */
function RetryButton({ run }: { run: RunOut }) {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const retry = useMutation({
    // A fresh key per click; the button is disabled while pending, so one click is one run.
    mutationFn: () => api.submitRun(run.project_id, run.prompt, crypto.randomUUID(), run.id),
    onSuccess: (r) => {
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      void navigate(`/runs/${r.run_id}`);
    },
  });
  return (
    <div className="mt-2 flex flex-wrap items-center gap-3">
      <button type="button" onClick={() => retry.mutate()} disabled={retry.isPending}
        className="rounded bg-red-800 px-3 py-1 text-sm font-medium text-white disabled:opacity-40">
        {retry.isPending ? "Starting…" : "Retry"}
      </button>
      <span className="text-xs text-red-900">Starts a new run with the same request.</span>
      {retry.error && <span className="text-sm text-red-700" role="alert">{retry.error.message}</span>}
    </div>
  );
}

/** REJECTED, FAILED and CANCELED each get a clear panel above the tabs. */
export function FailurePanel({ run }: { run: RunOut }) {
  if (run.status === "CANCELED") {
    return (
      <div className="rounded border-2 border-slate-400 bg-slate-100 p-3 text-sm">
        <p className="font-semibold">■ Canceled</p>
        <p className="text-slate-600">This run was stopped. Anything it produced before stopping is still shown below.</p>
      </div>
    );
  }
  if (run.status === "REJECTED") {
    const unsupported = Array.isArray(run.spec?.unsupported) ? run.spec.unsupported as { request?: unknown; reason?: unknown }[] : [];
    return (
      <div className="rounded border-2 border-red-400 bg-red-50 p-3 text-sm text-red-950">
        <p className="font-semibold">Rejected: nothing in this request can be built</p>
        {unsupported.length > 0 && (
          <ul className="mt-1 list-disc pl-5">
            {unsupported.map((u, i) => (
              <li key={i}><span className="font-medium">{String(u.request)}</span>: {String(u.reason)}</li>
            ))}
          </ul>
        )}
        {/* The worker's message ends with the supported components list. */}
        <p className="mt-2">{errorField(run, "message") ?? "The request was rejected."}</p>
      </div>
    );
  }
  if (run.status === "FAILED") {
    return (
      <div className="rounded border-2 border-red-400 bg-red-50 p-3 text-sm text-red-950">
        <p className="font-semibold">
          Failed{errorField(run, "state") ? ` during ${errorField(run, "state")}` : ""}
          {errorField(run, "class") && (
            <code className="ml-2 rounded bg-red-100 px-1 py-0.5 text-xs">{errorField(run, "class")}</code>
          )}
        </p>
        <p className="mt-1 whitespace-pre-wrap">{errorField(run, "message") ?? "The run failed without a message."}</p>
        <RetryButton run={run} />
      </div>
    );
  }
  return null;
}
