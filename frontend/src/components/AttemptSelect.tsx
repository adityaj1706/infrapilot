import type { RunOut } from "../api/client";

/** Choose an attempt; `null` means "the latest". */
export function AttemptSelect({ run, value, onChange }: {
  run: RunOut; value: number | null; onChange: (attempt: number | null) => void;
}) {
  if (run.attempts.length === 0) return null;
  const latest = run.attempts[run.attempts.length - 1]!.attempt_no;
  return (
    <label className="flex items-center gap-2 text-xs text-slate-600">
      Attempt
      <select
        className="rounded border border-slate-300 bg-white px-1.5 py-0.5 text-xs"
        value={value ?? "latest"}
        onChange={(e) => onChange(e.target.value === "latest" ? null : Number(e.target.value))}
      >
        <option value="latest">latest ({latest})</option>
        {run.attempts.map((a) => (
          <option key={a.attempt_no} value={a.attempt_no}>
            {a.attempt_no} ({a.findings_count} findings)
          </option>
        ))}
      </select>
    </label>
  );
}
