import type { components } from "./schema";

type Schemas = components["schemas"];
export type ProjectWithLastRun = Schemas["ProjectWithLastRun"];
export type ProjectOut = Schemas["ProjectOut"];
export type RunAccepted = Schemas["RunAccepted"];
export type RunOut = Schemas["RunOut"];
export type RunFiles = Schemas["RunFiles"];
export type RunFindings = Schemas["RunFindings"];
export type CancelResult = Schemas["CancelResult"];
export type ApproveResult = Schemas["ApproveResult"];
export type AcceptanceIn = Schemas["AcceptanceIn"];
type ErrorBody = Schemas["ErrorBody"];

export const API_BASE = (import.meta.env.VITE_API_BASE || "http://127.0.0.1:8000/api").replace(/\/+$/, "");

/** Every failed call: the API's {error: {code, message, details}}, or a network/HTTP fallback. */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details: Record<string, unknown>;

  constructor(status: number, code: string, message: string, details: Record<string, unknown> = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

function isErrorBody(body: unknown): body is ErrorBody {
  if (typeof body !== "object" || body === null || !("error" in body)) return false;
  const e = (body as { error: unknown }).error;
  return typeof e === "object" && e !== null && "code" in e && "message" in e;
}

async function request<T>(path: string, init: { method?: string; body?: unknown; headers?: Record<string, string> } = {}): Promise<T> {
  const headers: Record<string, string> = { ...init.headers };
  if (init.body !== undefined) headers["Content-Type"] = "application/json";
  let res: Response;
  try {
    res = await fetch(API_BASE + path, {
      method: init.method ?? "GET",
      headers,
      body: init.body === undefined ? undefined : JSON.stringify(init.body),
    });
  } catch {
    throw new ApiError(0, "network_error", `Cannot reach the API at ${API_BASE}. Is it running (make api)?`);
  }
  const body: unknown = await res.json().catch(() => null);
  if (!res.ok) {
    if (isErrorBody(body)) {
      throw new ApiError(res.status, body.error.code, body.error.message, body.error.details ?? {});
    }
    throw new ApiError(res.status, "http_error", `The API answered HTTP ${res.status}.`);
  }
  return body as T;
}

export const api = {
  listProjects: () => request<ProjectWithLastRun[]>("/projects"),
  createProject: (name: string, githubRepo: string | null) =>
    request<ProjectOut>("/projects", { method: "POST", body: { name, github_repo: githubRepo } }),
  /** `parentRunId`: a retry of that run (same project). */
  submitRun: (projectId: number, prompt: string, idempotencyKey: string, parentRunId?: string) =>
    request<RunAccepted>(`/projects/${projectId}/runs`, {
      method: "POST",
      body: parentRunId ? { prompt, parent_run_id: parentRunId } : { prompt },
      headers: { "Idempotency-Key": idempotencyKey },
    }),
  /** 204 on success; 409 project_busy (details.active_run_ids) while a run is active. */
  deleteProject: (projectId: number) => request<null>(`/projects/${projectId}`, { method: "DELETE" }),
  getRun: (runId: string) => request<RunOut>(`/runs/${encodeURIComponent(runId)}`),
  getFiles: (runId: string, attempt?: number) =>
    request<RunFiles>(`/runs/${encodeURIComponent(runId)}/files${attempt ? `?attempt=${attempt}` : ""}`),
  getFindings: (runId: string, attempt?: number) =>
    request<RunFindings>(`/runs/${encodeURIComponent(runId)}/findings${attempt ? `?attempt=${attempt}` : ""}`),
  cancelRun: (runId: string) => request<CancelResult>(`/runs/${encodeURIComponent(runId)}/cancel`, { method: "POST" }),
  approveRun: (runId: string, accepted: AcceptanceIn[]) =>
    request<ApproveResult>(`/runs/${encodeURIComponent(runId)}/approve`, {
      method: "POST",
      body: { accepted_findings: accepted },
    }),
  eventsUrl: (runId: string) => `${API_BASE}/runs/${encodeURIComponent(runId)}/events`,
};
