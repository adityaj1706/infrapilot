import { type RunStatus, type Tone, statusBadge } from "../lib/status";

export const TONE_CLASSES: Record<Tone, string> = {
  neutral: "bg-slate-100 text-slate-700 ring-slate-300",
  working: "bg-blue-50 text-blue-800 ring-blue-300",
  ok: "bg-emerald-50 text-emerald-800 ring-emerald-300",
  bad: "bg-red-50 text-red-800 ring-red-300",
  muted: "bg-slate-200 text-slate-600 ring-slate-400",
};

export function StatusBadge({ status }: { status: RunStatus }) {
  const { label, tone } = statusBadge(status);
  return (
    <span className={`inline-flex items-center rounded px-2 py-0.5 text-xs font-medium ring-1 ring-inset ${TONE_CLASSES[tone]}`}>
      {label}
    </span>
  );
}
