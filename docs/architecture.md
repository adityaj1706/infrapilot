# InfraPilot architecture

This document describes the code as it is (2026-12-06, after Task 20). The
original design, with its reasoning, is in [blueprint.md](blueprint.md). The
decisions are recorded one per file in [adr/](adr/README.md). Paths are relative
to `backend/` unless they start with another top-level folder.

## 1. Processes and the one boundary

```mermaid
flowchart LR
  subgraph compose["docker compose (all ports on 127.0.0.1)"]
    WEB[web<br/>nginx, static bundle<br/>:8080]
    API[api<br/>FastAPI / uvicorn<br/>:8000]
    DB[(db<br/>PostgreSQL 16)]
    WK[worker<br/>python -m app.runs.worker]
    MIG[migrate<br/>one-shot]
  end
  Browser -->|loads the bundle| WEB
  Browser -->|REST + SSE, CORS| API
  API --> DB
  MIG --> DB
  WK --> DB
  WK -->|/var/run/docker.sock| D[Docker daemon]
  D --> SB[sandbox container<br/>network none]
  D --> IC[cost container<br/>egress]
  WK --> G[Gemini API]
  WK --> GH[api.github.com]
  IC --> P[pricing.api.infracost.io]
```

**The rule:** the API only reads and writes PostgreSQL (invariant 7). It never
calls the LLM, Docker or GitHub. The worker does every slow or external step. The
two never call each other: the API inserts a `QUEUED` run, and the worker claims
it. This means:

- an API restart never loses work;
- a worker crash loses at most one step, which is then retried (section 4);
- only the worker needs secrets or the Docker socket.

| Process | Entry point | Gets |
|---|---|---|
| API | `app/api/main.py` `create_app` | `DATABASE_URL`, `CORS_ORIGINS` |
| Worker | `app/runs/worker.py` `main` | `DATABASE_URL`, the LLM / Infracost / GitHub keys, `REPLAY_MODE`, the Docker socket |
| Migrate | `alembic upgrade head && python -m app.models.seed` | `DATABASE_URL` |
| Web | `frontend/Dockerfile` (nginx serving `dist/`) | nothing: `VITE_API_BASE` is baked into the bundle at build time |

In compose, `x-backend` builds one image (`backend/Dockerfile`) and uses it for the
API, the worker and migrate. Environment variables are listed per service. There
is no `env_file`, so a local `.env` can't leak into the API. The worker runs as
uid 10002 and joins the socket's group (`group_add: ${DOCKER_GID:-0}`). Compose
also builds the two tool images (`sandbox-image`, `platform: linux/amd64`;
`infracost-image`, native) under the tags the code uses
(`app/sandbox/runner.py` `SANDBOX_IMAGE`, `app/integrations/infracost.py`
`INFRACOST_IMAGE`). The worker starts only after both have built and printed
their tool's version.

## 2. Data model

Six tables (`app/models/tables.py`; migrations `0001_initial`,
`0002_accepted_findings`):

| Table | Holds | Notes |
|---|---|---|
| `users` | the seeded demo user | no login yet |
| `projects` | name, optional `github_repo` | `ON DELETE CASCADE` to runs |
| `runs` | prompt, `status`, current `spec`, `explicit_paths`, `attempt_count`, `cost`, `error`, `accepted_findings`, `idempotency_key`, `cancel_requested`, lease (`locked_by`, `heartbeat_at`), PR fields, `parent_run_id` | the row is also the job |
| `run_attempts` | per attempt: `spec`, `spec_hash`, `findings`, `patches`, `tool_results` | one per generate/validate pass |
| `artifacts` | `(run_id, attempt_no, path)` unique, `content` | the `.tf` files; upserts make a retried step idempotent |
| `run_events` | `type`, `payload`, ordered by `id` | the timeline and the SSE stream |

`status` is text plus a CHECK constraint, not a PostgreSQL enum. A partial
unique index allows **one active run per project**. Each migration freezes its own
copy of the status lists, and `tests/unit/test_migration_statuses.py` fails if
`app/runs/states.py` drifts from them.

## 3. The run state machine

`app/runs/states.py` holds the whole table. `assert_transition` guards every status
change (invariant 4).

```mermaid
stateDiagram-v2
  [*] --> QUEUED
  QUEUED --> PARSING
  PARSING --> GENERATING
  PARSING --> REJECTED: nothing supported / secret in prompt
  GENERATING --> VALIDATING
  VALIDATING --> REPAIRING: an auto_fix finding
  VALIDATING --> ESTIMATING
  REPAIRING --> GENERATING: patch applied
  REPAIRING --> ESTIMATING: stopped (cap, no_progress, no_patch, cycle)
  ESTIMATING --> READY: estimate or "unavailable"
  READY --> PUBLISHING: approve
  PUBLISHING --> PUBLISHED
  PUBLISHING --> READY: publish failed
  PUBLISHED --> [*]
```

- **FAILED** can be reached from every working state except QUEUED and
  PUBLISHING: system errors, invalid LLM output, `too_many_recoveries`.
  PUBLISHING returns to READY instead, because the files are still good.
- **CANCELED** can be reached from every non-terminal state except PUBLISHING,
  because a half-made PR would be worse than finishing it.
- Terminal states: PUBLISHED, REJECTED, FAILED, CANCELED.
- `MAX_REPAIR_ATTEMPTS = 3`.

Every transition happens in one transaction: `assert_transition`, the status
update, the step's results and a `run_events` row.

## 4. Worker: queue, lease and recovery

`app/runs/worker.py`, `app/runs/steps.py`.

- **Claim:** `SELECT ... FOR UPDATE SKIP LOCKED` picks the oldest run that is
  either QUEUED or active with a stale heartbeat. The same query does both, and
  it uses the database's clock, never the worker's.
- **Heartbeat:** a background thread updates `heartbeat_at` every 10 s while a step
  runs. It is stopped in `finally`, so a worker that hits a database error goes
  stale and gets recovered, instead of being kept alive forever.
- **Stale:** a run with no heartbeat for 180 s. **Recovery cap:** 3. After that the
  run is FAILED `too_many_recoveries`, so a run that crashes the worker every time
  can't loop forever.
- **Lease check:** before every write, the worker re-reads the row under a lock
  and writes only if it still holds the lease (`locked_by`). A paused worker whose
  run was recovered writes nothing.
- **Steps return a `write` closure:** slow work happens outside the transaction,
  and the results, status and event are committed together. A crash before the
  commit leaves no trace, so the step simply runs again.
- **Cancel** is rechecked under the row lock at commit. A cancel that arrives
  during the sandbox ends CANCELED, not READY. It does not kill the container
  (known gap).
- **Container cleanup** (`app/runs/cleanup.py`, on start and every 5 min): a
  container labelled `infrapilot.run_id` is removed only when its run is READY or
  terminal, active with a stale heartbeat, or unknown to this database and older
  than 1 h. A container without that label is never touched.
- Idle poll: 1 s.

## 5. From prompt to spec (the LLM boundary)

`app/spec/models.py` (`InfraSpec`), `app/spec/parser.py`, `app/integrations/llm.py`.

- **The spec is the only thing the LLM produces.** Every field is an enum, a
  bounded integer, or a name matching `^[a-z][a-z0-9-]{1,30}$`. That regex is
  also the HCL injection defence. Unknown fields are refused.
- **The call:** Gemini (`google-genai`) with `response_mime_type=application/json`
  and the spec's JSON schema, with its `default` keywords removed. The prompt
  wraps the user's text as data. Output that fails validation gets **one re-ask**
  that quotes the errors. A second failure ends the run FAILED
  `llm_invalid_output`.
- **Budget:** one deadline covers the whole parse (`LLM_DEADLINE_S`, 60 s):
  retries on 429, 5xx and timeouts, backoff, the re-ask, and an optional
  `LLM_FALLBACK_MODEL` tried once. The default model is `gemini-3.6-flash`
  (see ADR 0007).
- **Provenance:** the model lists the JSON pointers the user stated in `explicit`.
  Those become `runs.explicit_paths`, which is the repair lock (section 7) and the
  "You asked" tag in the UI.
- **Secrets in prompts:** the API and the worker both refuse an obvious secret
  (an AWS key id, a private key block, a GitHub token, `password=`...) with
  `possible_secret`. This is narrow by design.
- **Providers:** `LLM_PROVIDER=gemini` (needs `LLM_API_KEY`) or `fake` (a fixed
  `DEMO_SPEC`, or `LLM_FAKE_SPEC=<file>`).
- **Replay mode** (`REPLAY_MODE=1`, `app/integrations/replay.py`): the recorded
  answer goes through the real parser. Parsing is unchanged.

## 6. Spec to Terraform

`app/terraform/renderer.py` and `app/terraform/templates/` are the **only** place
HCL is produced (invariant 2).

- Files: `versions.tf`, `providers.tf`, `variables.tf`, `network.tf`,
  `service_<name>.tf`, `database.tf`, `storage.tf`, `outputs.tf`. They are flat,
  with no modules, no provisioners and no `external` data sources.
- Resource types are fixed by the templates, so the allowlist is part of the
  structure.
- The database password uses `manage_master_user_password` (RDS-managed secret),
  so no password is in any file.
- Golden-file tests pin each template's output for known specs.

## 7. Validation, findings and repair

**Sandbox** (`app/sandbox/runner.py`, `sandbox/runner.py`, `sandbox/Dockerfile`):

| Setting | Value |
|---|---|
| Image | Terraform 1.17.2, AWS provider 6.74.0 as an unpacked filesystem mirror (`linux_amd64`), Checkov locked with hashes; base pinned by digest |
| Command | the image's fixed entrypoint; argv lists `fmt`, `init -backend=false`, `validate -json`, `checkov`; never a shell (invariant 5) |
| Network | none |
| User | 10001, all capabilities dropped, `no-new-privileges` |
| Filesystem | read-only root; tmpfs `/work` 32 MiB, `/tmp` 32 MiB, `/dev/shm` 8 MiB, all `noexec,nosuid,nodev`; largest file 16 MiB (`RLIMIT_FSIZE`) |
| Limits | 1 CPU, 256 pids, 1608 MiB memory (1.5 GiB process budget + every tmpfs, since tmpfs pages count toward the limit), 120 s timeout |
| Transfer | tar on stdin, one JSON result on stdout, logs on stderr, over one Docker attach socket (`StreamPump`); stdout capped at 20 MB |
| Host exposure | no mounts, no environment, no secrets, no Docker socket; labels `infrapilot.sandbox=1`, `infrapilot.run_id`; always removed |

Memory measurements: a full run needs at least 512 MiB on amd64 and 768 MiB under
Rosetta emulation. A tmpfs that fills up gives `disk_full` and the run fails with
`sandbox_disk_full`. That is a clean error, not an OOM kill, because the memory
limit covers every tmpfs.

**Findings** (`app/findings/normalise.py`, `rules.py`, `models.py`): Checkov
and `validate` output is normalised to one `Finding` shape and classified:

| Class | Meaning | What happens |
|---|---|---|
| `internal` | our template is wrong | the run fails, never repaired |
| `auto_fix` | the rule table has a spec patch | REPAIRING |
| `llm_fix` | no rule (an unknown check) | stays open; needs acceptance (no LLM repair yet) |
| `needs_user` | a cost or requirement trade-off (e.g. WAF for a public `prod` service) | needs acceptance |
| `accepted_baseline` | a documented skip | shown, never blocks |

Every `auto_fix` rule is proven against real Checkov by
`tests/integration/test_rule_liveness_docker.py`: the problem spec fires it, and
the fixed spec clears it. Rules that can never fire on these templates are kept
in `rules.RETIRED`, each with its reason.

**Repair** (`app/findings/repair.py`, `app/spec/patches.py`): rule patches go
through `apply_patches` (invariant 3), which enforces:

1. **Closed vocabulary.** Only paths matching `TUNABLE` can change: bucket
   `encryption|versioning|public_read`, and database
   `multi_az|backup_days|deletion_protection|storage_gb`.
2. **Requirement lock.** A path the user stated (in `explicit`, or under one) is
   refused as `locked_by_user`, and the finding becomes `needs_user`.
3. **Re-validation** of the patched spec.

The loop stops with a `repair_stopped` event on `cap` (3 attempts),
`no_progress`, `no_patch` or `cycle` (a spec hash it has already tried). Each
applied or locked patch writes a `repair` event.

## 8. Cost container (Infracost)

`app/integrations/infracost.py`, `infracost/Dockerfile`.

- The v0.10.54 release binary, checked against a pinned SHA-256, on distroless
  static, user `nonroot`. It builds natively for amd64 and arm64.
- The container: outbound network, 1 CPU, 256 MiB, 128 pids, no capabilities,
  60 s timeout, labels `infrapilot.infracost=1` and `infrapilot.run_id`. Its only
  variable from the worker is `INFRACOST_API_KEY`. Files go in and out through the
  Docker archive API.
- **Gap:** its root filesystem is writable (see the README's known limitations).
- **Data sent:** price queries (`POST /graphql`: resource types and the
  attributes that set a price), plus one usage event per run that v0.10.54 can't
  turn off. The event holds the CLI version and platform, flag names, run timing,
  counts by resource type, and a random `installId`. It never holds file
  contents, resource names, tags, the spec or the prompt. Update checks, Cloud
  upload and `.env` loading are disabled.
- **It never blocks a run.** No key, a timeout, a CLI error or a missing image
  records `{source: "unavailable", reason, message}`, with the key redacted from
  the message.
- **Cache:** an estimate is reused for 24 h by runs with byte-identical files
  (`files_hash`) priced by the same CLI version. Replayed estimates are tagged
  `v0.10.54+replay`, so they never match a real run.

## 9. API and live progress

`app/api/`.

- Routes: projects (create, list, delete), submit (with `Idempotency-Key`), run
  status, files, findings (`?attempt=N`), cancel, approve, PR, and SSE events.
  Errors share one shape (`ErrorBody`).
- **SSE** (`app/api/events.py`): the API tails `run_events`, polling every 0.5 s,
  with a 15 s keepalive. Each event's id is its `run_events.id`, so a reconnect
  with `Last-Event-ID` resumes exactly where it stopped. `event: end` closes the
  stream at READY or a terminal state.
- **Delete project** locks the project row first, then its runs. It answers 409
  `project_busy` while any run is active. A submit that loses the race gets 404,
  never a 500 or an orphan.
- **CORS:** exact origins from `CORS_ORIGINS`. The default is the Vite dev
  server, and compose sets the web origins. Allowed methods: GET, POST, DELETE.

## 10. Approval and publishing

**Approve** (`app/runs/approval.py`, `POST /runs/{id}/approve`):

- **Who blocks:** every finding on the latest attempt that isn't
  `accepted_baseline` is a blocker. Each needs exactly one acceptance, matched on
  `(check_id, resource)`, with a non-blank reason of at most 500 characters.
  Missing, blank, duplicate or unmatched acceptances give 409
  `approval_incomplete`.
- **Locking:** the row is locked, and READY → PUBLISHING plus the
  `accepted_findings` snapshot are written in one transaction.
- **Refused** with 409 `not_ready`, `run_active` or `no_github_repo`. In each
  case nothing is written.

**Publish** (`app/runs/steps.py` `publishing`, `app/integrations/github.py`):

- The publisher uses the **Git Data API** (blobs → tree → commit → ref), then
  `pulls`, with httpx and REST API version `2026-03-10`.
- The final attempt's files and a generated `README.md` (`app/runs/readme.py`)
  go into **one commit** on `infrapilot/run-<12 hex>`, under
  `infra/<project slug>-<project id>/`.
- **Folder rule:** the only files ever deleted from that folder are generated
  file names (`OUTPUT_FILES`, `service_<name>.tf`, `README.md`). Anything else a person put there is kept.
- **Reruns** reuse the branch and build on its head. Git trees are
  content-addressed, so an unchanged tree makes no new commit, and an open PR is
  reused.
- **Errors:**
  - A 422 on the ref update means the branch moved: the publisher re-reads and
    rebuilds once, then goes to READY with `branch_changed`.
  - 401, 403 and 404 are not retried.
  - 5xx, network errors and rate limits get 3 retries within 60 s.
  - Any failure returns the run to READY with a `publish_failed` event.

The PR body (`app/runs/pr_description.py`) puts user text in code spans and stays
under 60,000 characters.

## 11. Frontend

`frontend/`: React 19, Vite 8, TypeScript, Tailwind 4, TanStack Query 5.

- **Home:** projects, prompt, example prompts, and a delete dialog where you
  type the project name.
- **Run page:**
  - the timeline over SSE;
  - a Spec tab with "Changed by repair", "You asked" and "Assumed" tags;
  - a Files tab with Shiki highlighting;
  - a Findings tab with the attempt selector;
  - a Cost tab;
  - a reason box per blocker and a "Create pull request" footer;
  - the PR link, a Retry button for FAILED runs, and the replay banner.
- **Types** are generated from the API's OpenAPI schema (`make api-types`), and
  CI fails if they are stale.
- **Tests:** Vitest covers the pure logic in `src/lib/`. Playwright in `e2e/`
  covers the replay flow and delete against the real stack, and the failure
  states with route mocks.

## 12. Tests and CI

| Suite | Command | In CI |
|---|---|---|
| Unit (no Docker, no network) | `make test` | yes |
| PostgreSQL | `make test-db` | yes |
| Docker: sandbox, rule liveness, cost container | `make test-integration` | yes (`docker` job) |
| Worker crash/recovery and cost acceptance | `make test-acceptance` | yes (`docker` job) |
| Playwright end to end | `make test-e2e` | yes (`docker` job) |
| Compose demo smoke | `docker compose up` + `scripts/demo-smoke.sh` | yes (`compose` job) |
| Frontend typecheck, lint, Vitest, build, API types | `npm ...` | yes |
| Live Gemini, live GitHub PR, parser evals | `make test-llm`, `make test-github`, `make eval` | no (keys, cost) |

## Command-line tool

`python -m app.cli generate <spec.json> --out <dir>` renders a spec and runs it
through the sandbox. `--out` must be new or empty, and the CLI never overwrites
or deletes anything. The folder gets the `.tf` files and `result.json` (every
step's exit code, duration and output).

| Exit code | Meaning |
|---|---|
| 0 | fmt, init and validate passed and the Checkov scan completed (failed checks are a warning) |
| 1 | fmt, init or validate failed |
| 2 | bad input: invalid spec, unsupported component, `--out` not new/empty |
| 3 | sandbox problem: Docker unavailable, timeout, out of memory, out of writable space, or the Checkov scan did not complete |
| 130 | interrupted with Ctrl+C |

## Security summary

| Asset | Protection |
|---|---|
| Host filesystem | no mounts into any sandbox or cost container; files travel over stdin/stdout (sandbox) or the archive API (cost) |
| Host Docker (root-equivalent) | socket mounted into the worker only; containers get fixed settings, never user or LLM text |
| LLM, Infracost, GitHub keys | env only, worker only, `SecretStr`; the Infracost key goes only to the cost container; the GitHub token only to api.github.com |
| AWS | no credentials exist; no `plan`, no `apply` |
| The user's stated requirements | the repair lock in `apply_patches` |
| External side effects | the approval gate; one PR to the configured repo, in one folder |
| Network from generated code | the sandbox has no network; the tools run offline from the baked mirror |
