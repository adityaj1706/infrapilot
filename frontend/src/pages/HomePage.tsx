import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Link, useNavigate } from "react-router";
import { ApiError, api } from "../api/client";
import { StatusBadge } from "../components/StatusBadge";

// Buckets and PostgreSQL only: specs with services fail in GENERATING until the service template exists.
export const EXAMPLE_PROMPTS = [
  "A private S3 bucket called release-artifacts, and a Postgres 16 database called orders on db.t4g.small with 50 GB of storage.",
  "Two buckets for the staging environment: uploads, and public-docs which is publicly readable.",
  "A scratch Postgres database for a load test in us-west-2 with deletion protection off and zero days of backups.",
];

function SubmitError({ error }: { error: Error }) {
  if (error instanceof ApiError && error.code === "run_active" && typeof error.details.active_run_id === "string") {
    return (
      <p className="text-sm text-red-700">
        {error.message}.{" "}
        <Link className="font-medium underline" to={`/runs/${error.details.active_run_id}`}>Open the active run</Link>
      </p>
    );
  }
  // possible_secret and every other API error: the API's own message.
  return <p className="text-sm text-red-700">{error.message}</p>;
}

export function HomePage() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const projects = useQuery({ queryKey: ["projects"], queryFn: api.listProjects });
  const [chosen, setChosen] = useState<number | null>(null);
  const [newName, setNewName] = useState("");
  const [prompt, setPrompt] = useState("");

  const projectId = chosen ?? projects.data?.[0]?.id ?? null;

  const create = useMutation({
    mutationFn: (name: string) => api.createProject(name),
    onSuccess: (p) => {
      setNewName("");
      setChosen(p.id);
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
    },
  });

  const submit = useMutation({
    // A new key per click. The button is disabled while pending, so a double-click
    // cannot send two keys (two keys would mean two runs, or a run_active 409).
    mutationFn: (vars: { projectId: number; prompt: string }) =>
      api.submitRun(vars.projectId, vars.prompt, crypto.randomUUID()),
    onSuccess: (r) => {
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      void navigate(`/runs/${r.run_id}`);
    },
  });

  const onCreate = (e: FormEvent) => {
    e.preventDefault();
    if (newName.trim() && !create.isPending) create.mutate(newName.trim());
  };
  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (projectId !== null && prompt.trim() && !submit.isPending) submit.mutate({ projectId, prompt });
  };

  return (
    <div className="grid gap-6 md:grid-cols-[18rem_1fr]">
      <section>
        <h2 className="mb-2 text-sm font-semibold uppercase tracking-wide text-slate-500">Projects</h2>
        {projects.isPending && <p className="text-sm text-slate-500">Loading…</p>}
        {projects.error && <p className="text-sm text-red-700">{projects.error.message}</p>}
        <ul className="space-y-1">
          {projects.data?.map((p) => (
            <li key={p.id}>
              <button
                type="button"
                onClick={() => setChosen(p.id)}
                className={`flex w-full items-center justify-between gap-2 rounded border px-3 py-2 text-left text-sm ${p.id === projectId ? "border-slate-800 bg-white" : "border-slate-200 hover:bg-white"}`}
              >
                <span className="truncate font-medium">{p.name}</span>
                {p.last_run && <StatusBadge status={p.last_run.status} />}
              </button>
              {p.id === projectId && p.last_run && (
                <Link className="ml-3 text-xs text-slate-600 underline" to={`/runs/${p.last_run.id}`}>Latest run</Link>
              )}
            </li>
          ))}
        </ul>
        {projects.data?.length === 0 && <p className="text-sm text-slate-500">No projects yet. Create one below.</p>}
        <form onSubmit={onCreate} className="mt-3 flex gap-2">
          <input
            value={newName}
            onChange={(e) => setNewName(e.target.value)}
            maxLength={100}
            placeholder="New project name"
            className="min-w-0 flex-1 rounded border border-slate-300 px-2 py-1 text-sm"
          />
          <button type="submit" disabled={!newName.trim() || create.isPending}
            className="rounded border border-slate-800 px-3 py-1 text-sm disabled:opacity-40">
            Create
          </button>
        </form>
        {create.error && <p className="mt-1 text-sm text-red-700">{create.error.message}</p>}
      </section>

      <section>
        <h2 className="mb-2 text-sm font-semibold uppercase tracking-wide text-slate-500">Describe the infrastructure</h2>
        <form onSubmit={onSubmit} className="space-y-3">
          <textarea
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            rows={5}
            maxLength={4000}
            placeholder="e.g. a private S3 bucket for build artifacts and a small Postgres database"
            className="w-full rounded border border-slate-300 p-2 font-mono text-sm"
          />
          <div className="flex flex-wrap gap-2">
            {EXAMPLE_PROMPTS.map((ex) => (
              <button key={ex} type="button" onClick={() => setPrompt(ex)}
                className="max-w-full truncate rounded-full border border-slate-300 bg-white px-3 py-1 text-xs hover:border-slate-500"
                title={ex}>
                {ex}
              </button>
            ))}
          </div>
          <div className="flex items-center gap-3">
            <button type="submit" disabled={projectId === null || !prompt.trim() || submit.isPending}
              className="rounded bg-slate-900 px-4 py-1.5 text-sm font-medium text-white disabled:opacity-40">
              {submit.isPending ? "Submitting…" : "Submit"}
            </button>
            {projectId === null && <span className="text-sm text-slate-500">Create a project first.</span>}
          </div>
          {submit.error && <SubmitError error={submit.error} />}
        </form>
      </section>
    </div>
  );
}
