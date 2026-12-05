import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useState } from "react";
import { Link } from "react-router";
import { type ProjectWithLastRun, api } from "../api/client";
import { DELETE_WARNING, busyRunIds, canConfirmDelete } from "../lib/deleteProject";

/** Confirm by typing the project's name. No browser confirm(): it blocks the page and
 * cannot show which runs are still active. */
export function DeleteProjectDialog({ project, onClose, onDeleted }: {
  project: ProjectWithLastRun; onClose: () => void; onDeleted: () => void;
}) {
  const queryClient = useQueryClient();
  const titleId = useId();
  const [typed, setTyped] = useState("");
  const remove = useMutation({
    mutationFn: () => api.deleteProject(project.id),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      onDeleted();
    },
  });
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape" && !remove.isPending) onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, remove.isPending]);

  const busy = busyRunIds(remove.error);
  const ok = canConfirmDelete(typed, project.name);
  return (
    <div className="fixed inset-0 z-10 flex items-center justify-center bg-slate-900/40 p-4">
      <div role="dialog" aria-modal="true" aria-labelledby={titleId}
        className="w-full max-w-md space-y-3 rounded border border-slate-300 bg-white p-4 shadow-lg">
        <h2 id={titleId} className="font-semibold">Delete project “{project.name}”?</h2>
        <p className="text-sm text-slate-700">{DELETE_WARNING}</p>
        <form onSubmit={(e) => { e.preventDefault(); if (ok && !remove.isPending) remove.mutate(); }} className="space-y-3">
          <label className="block text-sm">
            Type <span className="font-mono font-medium">{project.name}</span> to confirm
            <input autoFocus value={typed} onChange={(e) => setTyped(e.target.value)} aria-label="Project name to confirm"
              className="mt-1 w-full rounded border border-slate-300 px-2 py-1 text-sm" />
          </label>
          {busy !== null && (
            <div className="rounded bg-amber-50 p-2 text-sm text-amber-900" role="alert">
              <p>These runs are still working. Wait for them to finish, or cancel them, then delete again:</p>
              <ul className="mt-1 list-disc pl-5">
                {busy.map((id) => <li key={id}><Link className="underline" to={`/runs/${id}`}>run {id.slice(0, 8)}</Link></li>)}
              </ul>
            </div>
          )}
          {remove.error && busy === null && <p className="text-sm text-red-700" role="alert">{remove.error.message}</p>}
          <div className="flex justify-end gap-2">
            <button type="button" onClick={onClose} disabled={remove.isPending}
              className="rounded border border-slate-300 px-3 py-1 text-sm">Cancel</button>
            <button type="submit" disabled={!ok || remove.isPending}
              className="rounded bg-red-700 px-3 py-1 text-sm font-medium text-white disabled:opacity-40">
              {remove.isPending ? "Deleting…" : "Delete"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
