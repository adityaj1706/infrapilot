/**
 * Starts the e2e stack and returns its teardown (Playwright calls it at the end):
 *
 *   e2e database   python -m scripts.e2e reset: <db>_e2e dropped, migrated, seeded
 *   API            127.0.0.1:8001, CORS allows only the e2e web origin
 *   worker         REPLAY_MODE=1, no GitHub token; the real sandbox
 *   web            the built app (vite build, then vite preview) on localhost:5174,
 *                  talking to the API on 8001. Not a second dev server: Vite refuses
 *                  one while `make web` runs, and this tests the bundle that ships.
 *
 * Never reuses a running server: if a port is taken it stops with a clear message,
 * since tests against an unknown server (or the dev database) prove nothing.
 * Process output goes to test-results/e2e-logs/ (CI uploads it on failure).
 */
import { type ChildProcess, spawn, spawnSync } from "node:child_process";
import { closeSync, mkdirSync, openSync, readFileSync } from "node:fs";
import net from "node:net";
import path from "node:path";
import { API_BASE, API_PORT, WEB_ORIGIN, WEB_PORT } from "./stack";

const FRONTEND = path.resolve(import.meta.dirname, "..");
const BACKEND = path.resolve(FRONTEND, "..", "backend");
const PYTHON = path.join(BACKEND, ".venv", "bin", "python");
const LOGS = path.join(FRONTEND, "test-results", "e2e-logs");
const DIST = path.join(FRONTEND, "node_modules", ".tmp", "e2e-dist"); // not dist/: that is the dev build
const VITE = path.join(FRONTEND, "node_modules", ".bin", "vite");
const START_TIMEOUT_MS = 60_000;

/** True if something accepts connections on host:port. */
function listening(port: number, host: string): Promise<boolean> {
  return new Promise((resolve) => {
    const s = net.connect({ port, host });
    const done = (v: boolean) => { s.destroy(); resolve(v); };
    s.once("connect", () => done(true));
    s.once("error", () => done(false));
    s.setTimeout(1000, () => done(false));
  });
}

async function assertFree(port: number, what: string): Promise<void> {
  // localhost may resolve to either address family, so check both.
  for (const host of ["127.0.0.1", "::1"]) {
    if (await listening(port, host)) {
      throw new Error(
        `make test-e2e: port ${port} (${what}) is already in use on ${host}. The e2e test starts its own ` +
        `API on ${API_PORT} and web server on ${WEB_PORT} and never reuses a running one. ` +
        `Stop whatever is listening (lsof -nP -iTCP:${port} -sTCP:LISTEN) and run it again.`);
    }
  }
}

interface Proc { name: string; child: ChildProcess; log: string }

function start(name: string, cmd: string, args: string[], cwd: string, env: NodeJS.ProcessEnv = {}): Proc {
  const log = path.join(LOGS, `${name}.log`);
  const fd = openSync(log, "w");
  // detached: its own process group, so teardown also stops anything it spawned.
  const child = spawn(cmd, args, { cwd, env: { ...process.env, ...env }, stdio: ["ignore", fd, fd], detached: true });
  closeSync(fd);
  return { name, child, log };
}

function tail(p: Proc): string {
  try {
    return readFileSync(p.log, "utf8").split("\n").slice(-20).join("\n");
  } catch {
    return "(no log)";
  }
}

async function waitFor(p: Proc, ready: () => Promise<boolean>): Promise<void> {
  const deadline = Date.now() + START_TIMEOUT_MS;
  while (Date.now() < deadline) {
    if (p.child.exitCode !== null || p.child.signalCode !== null) {
      throw new Error(`e2e ${p.name} exited during startup (see ${p.log}):\n${tail(p)}`);
    }
    if (await ready().catch(() => false)) return;
    await new Promise((r) => setTimeout(r, 250));
  }
  throw new Error(`e2e ${p.name} not ready after ${START_TIMEOUT_MS / 1000} s (see ${p.log}):\n${tail(p)}`);
}

async function stop(procs: Proc[]): Promise<void> {
  await Promise.all(procs.map((p) => new Promise<void>((resolve) => {
    if (p.child.exitCode !== null || p.child.signalCode !== null || p.child.pid === undefined) return resolve();
    p.child.once("exit", () => resolve());
    try {
      process.kill(-p.child.pid, "SIGTERM");
    } catch {
      return resolve(); // already gone
    }
    setTimeout(() => { try { process.kill(-p.child.pid!, "SIGKILL"); } catch { /* gone */ } }, 10_000).unref();
  })));
}

export default async function globalSetup(): Promise<() => Promise<void>> {
  await assertFree(API_PORT, "e2e API");
  await assertFree(WEB_PORT, "e2e web server");
  mkdirSync(LOGS, { recursive: true });

  const reset = spawnSync(PYTHON, ["-m", "scripts.e2e", "reset"], { cwd: BACKEND, encoding: "utf8" });
  if (reset.status !== 0) {
    throw new Error(`e2e database reset failed (is PostgreSQL up? make db):\n${reset.stderr || reset.error}`);
  }
  // The API base is compiled into the bundle.
  const build = spawnSync(VITE, ["build", "--outDir", DIST, "--emptyOutDir", "--logLevel", "warn"],
    { cwd: FRONTEND, encoding: "utf8", env: { ...process.env, VITE_API_BASE: API_BASE } });
  if (build.status !== 0) throw new Error(`e2e frontend build failed:\n${build.stderr || build.stdout}`);

  const procs: Proc[] = [];
  try {
    const api = start("api", PYTHON, ["-m", "scripts.e2e", "api", "--port", String(API_PORT), "--origin", WEB_ORIGIN], BACKEND);
    procs.push(api);
    const worker = start("worker", PYTHON, ["-m", "scripts.e2e", "worker"], BACKEND);
    procs.push(worker);
    const web = start("web", VITE,
      ["preview", "--outDir", DIST, "--host", "localhost", "--port", String(WEB_PORT), "--strictPort"], FRONTEND);
    procs.push(web);

    await waitFor(api, async () => (await fetch(`${API_BASE}/projects`)).status === 200);
    await waitFor(worker, async () => readFileSync(worker.log, "utf8").includes("REPLAY MODE"));
    await waitFor(web, async () => (await fetch(WEB_ORIGIN)).ok);
  } catch (err) {
    await stop(procs);
    throw err;
  }
  return () => stop(procs);
}
