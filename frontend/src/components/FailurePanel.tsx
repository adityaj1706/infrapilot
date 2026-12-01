import type { RunOut } from "../api/client";

function errorField(run: RunOut, key: string): string | null {
  const v = run.error?.[key];
  return typeof v === "string" ? v : null;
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
      </div>
    );
  }
  return null;
}
