import { formatEvent, type RunEvent } from "../lib/timeline";

const DOT: Record<string, string> = {
  neutral: "bg-slate-400", working: "bg-blue-500", ok: "bg-emerald-500", bad: "bg-red-500", muted: "bg-slate-500",
};

export function Timeline({ events, spec }: { events: RunEvent[]; spec: Record<string, unknown> | null }) {
  if (events.length === 0) return <p className="text-sm text-slate-500">Waiting for events…</p>;
  return (
    <ol className="space-y-3">
      {events.map((event) => {
        const entry = formatEvent(event, spec);
        return (
          <li key={event.id} className="flex gap-3">
            <span className={`mt-1.5 h-2 w-2 shrink-0 rounded-full ${DOT[entry.tone]}`} />
            <div className="min-w-0">
              <div className="flex items-baseline gap-2">
                <span className="text-sm font-medium">{entry.title}</span>
                <time className="text-xs text-slate-500 tabular-nums" dateTime={event.created_at}>
                  {new Date(event.created_at).toLocaleTimeString()}
                </time>
              </div>
              {entry.detail && <p className="break-words text-xs text-slate-600">{entry.detail}</p>}
            </div>
          </li>
        );
      })}
    </ol>
  );
}
