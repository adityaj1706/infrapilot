/**
 * Failure and edge states, with the API mocked by Playwright's route interception:
 * each state is rendered exactly, without having to drive the worker into it.
 * Only the web server is used; the mocked run ids never reach the real API.
 */
import { type Page, type Route, expect, test } from "@playwright/test";
import type { components } from "../src/api/schema";
import { API_BASE } from "./stack";

type RunOut = components["schemas"]["RunOut"];

const PROJECT = 41;
const NOW = "2026-12-05T12:00:00Z";

function run(id: string, over: Partial<RunOut>): RunOut {
  return {
    id, project_id: PROJECT, parent_run_id: null, status: "QUEUED", prompt: "a private bucket for assets",
    spec: null, explicit_paths: [], attempt_count: 0, attempts: [], repairs: [], cost: null, cost_source: null,
    error: null, cancel_requested: false, accepted_findings: null, pr: null, replay: false,
    created_at: NOW, updated_at: NOW, ...over,
  };
}

const json = (route: Route, body: unknown, status = 200) =>
  route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });

/** The run, an event stream with the given events then `end` (or `stream` to control
 * the stream yourself), and empty files and findings. */
async function mockRun(page: Page, r: RunOut, opts: {
  events?: { type: string; payload: Record<string, unknown> }[];
  stream?: (route: Route) => Promise<void>;
} = {}) {
  const base = `${API_BASE}/runs/${r.id}`;
  await page.route((url) => url.href === base || url.href.startsWith(`${base}/`) || url.href.startsWith(`${base}?`),
    async (route) => {
      const path = new URL(route.request().url()).pathname.replace(`/api/runs/${r.id}`, "");
      if (path === "") return json(route, r);
      if (path === "/events") {
        if (opts.stream) return opts.stream(route);
        const lines = (opts.events ?? []).map((e, i) =>
          `id: ${i + 1}\ndata: ${JSON.stringify({ id: i + 1, ...e, created_at: NOW })}\n\n`);
        return route.fulfill({ status: 200, contentType: "text/event-stream",
                               body: lines.join("") + `event: end\ndata: ${JSON.stringify({ status: r.status })}\n\n` });
      }
      if (path === "/files") return json(route, { attempt: null, files: [] });
      if (path === "/findings") return json(route, { attempt: null, validated: false, findings: [], fixed: [], no_longer_reported: [] });
      return json(route, { error: { code: "not_found", message: "not mocked", details: {} } }, 404);
    });
}

const status = (from: string, to: string, error?: Record<string, string>) =>
  ({ type: "status", payload: error ? { from, to, error } : { from, to } });

test("REJECTED shows what was asked, why, and the supported components", async ({ page }) => {
  const message = "Nothing in the request is supported (a Kafka cluster: not supported). Supported: ECS Fargate services, one PostgreSQL database and S3 buckets (AWS).";
  await mockRun(page, run("00000000-0000-4000-8000-000000000001", {
    status: "REJECTED", prompt: "a Kafka cluster",
    spec: { name: "x", unsupported: [{ request: "a Kafka cluster", reason: "not supported" }] },
    error: { state: "PARSING", class: "unsupported", message },
  }), { events: [status("QUEUED", "PARSING"), status("PARSING", "REJECTED", { class: "unsupported", message })] });
  await page.goto("/runs/00000000-0000-4000-8000-000000000001");

  const panel = page.getByText("Rejected: nothing in this request can be built").locator("..");
  await expect(panel).toBeVisible();
  await expect(panel.getByRole("listitem")).toHaveText("a Kafka cluster: not supported");
  await expect(panel).toContainText("Supported: ECS Fargate services, one PostgreSQL database and S3 buckets");
  await expect(page.getByRole("button", { name: "Retry" })).toHaveCount(0); // retry is for FAILED only
});

test("FAILED shows the state and message; Retry starts a linked run with a fresh key", async ({ page }) => {
  const failedId = "00000000-0000-4000-8000-000000000002";
  const newId = "00000000-0000-4000-8000-000000000003";
  const err = { state: "VALIDATING", class: "sandbox_unavailable", message: "DockerException: daemon not running" };
  await mockRun(page, run(failedId, { status: "FAILED", error: err }),
    { events: [status("QUEUED", "PARSING"), status("VALIDATING", "FAILED", err)] });
  await mockRun(page, run(newId, { parent_run_id: failedId }), { stream: async () => { /* stays open */ } });

  const posts: { body: unknown; key: string | undefined }[] = [];
  await page.route(`${API_BASE}/projects/${PROJECT}/runs`, async (route) => {
    posts.push({ body: route.request().postDataJSON(), key: route.request().headers()["idempotency-key"] });
    await json(route, { run_id: newId, status: "QUEUED" }, 202);
  });

  await page.goto(`/runs/${failedId}`);
  await expect(page.getByText("Failed during VALIDATING")).toBeVisible();
  await expect(page.getByText("sandbox_unavailable", { exact: true })).toBeVisible();
  await expect(page.getByText("DockerException: daemon not running").first()).toBeVisible();

  await page.getByRole("button", { name: "Retry" }).click();
  await expect(page).toHaveURL(`/runs/${newId}`);
  expect(posts).toHaveLength(1);
  expect(posts[0]!.body).toEqual({ prompt: "a private bucket for assets", parent_run_id: failedId });
  expect(posts[0]!.key).toMatch(/^[0-9a-f-]{36}$/);
  const back = page.getByRole("link", { name: "run 00000000" });
  await expect(back).toHaveAttribute("href", `/runs/${failedId}`);
});

test("CANCELED stops the timeline with a clear marker", async ({ page }) => {
  await mockRun(page, run("00000000-0000-4000-8000-000000000004", { status: "CANCELED" }), {
    events: [status("QUEUED", "PARSING"), { type: "cancel_requested", payload: { status: "PARSING" } },
             status("PARSING", "CANCELED")],
  });
  await page.goto("/runs/00000000-0000-4000-8000-000000000004");
  await expect(page.getByText("■ Canceled")).toBeVisible();
  const timeline = page.getByRole("complementary");
  await expect(timeline.getByText("Cancel requested")).toBeVisible();
  await expect(timeline.getByText("Parsing → Canceled")).toBeVisible();
  await expect(page.getByRole("button", { name: "Cancel" })).toHaveCount(0);
});

test("a lost connection shows Reconnecting only after 3 seconds", async ({ page }) => {
  // A network failure (not an HTTP error) makes EventSource retry, staying CONNECTING.
  await mockRun(page, run("00000000-0000-4000-8000-000000000005", { status: "PARSING" }),
    { stream: (route) => route.abort("connectionreset") });
  await page.goto("/runs/00000000-0000-4000-8000-000000000005");
  await expect(page.getByText("Parsing", { exact: true }).first()).toBeVisible();
  const hint = page.getByText("Reconnecting…");
  await page.waitForTimeout(1500);
  await expect(hint).toHaveCount(0); // not for a brief blip
  await expect(hint).toBeVisible({ timeout: 5000 });
});

test("a run that no longer exists says so instead of looping on errors", async ({ page }) => {
  const id = "00000000-0000-4000-8000-000000000006";
  let calls = 0;
  await page.route((url) => url.href.startsWith(`${API_BASE}/runs/${id}`), async (route) => {
    calls++;
    await json(route, { error: { code: "not_found", message: "run not found", details: {} } }, 404);
  });
  await page.goto(`/runs/${id}`);
  await expect(page.getByText("This run no longer exists.")).toBeVisible();
  await expect(page.getByRole("link", { name: "Back to projects" })).toHaveAttribute("href", "/");
  const settled = calls;
  await page.waitForTimeout(3000);
  expect(calls - settled).toBeLessThanOrEqual(1); // no polling loop
});
