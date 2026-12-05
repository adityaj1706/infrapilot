# InfraPilot — Architecture & Implementation Blueprint

Nov 15, 2026 · @Aditya Jain

## 1. Executive recommendation

Build InfraPilot as a deterministic pipeline with two narrow LLM touchpoints. The LLM turns a prompt into a typed infrastructure spec, and later proposes spec patches for policy findings a rule table cannot fix. Terraform always comes from tested templates, never from the LLM.

| Decision | Choice | Rejected | Reason |
| --- | --- | --- | --- |
| Terraform generation | Typed spec rendered through Jinja2 templates | LLM-written HCL | Always valid syntax, testable, impossible to emit resources outside an allowlist |
| Orchestration | Hand-written state machine persisted in Postgres | LangGraph | One linear flow with one loop; easier to test and to defend in interviews |
| Background jobs | Postgres-backed queue, one worker process | Redis, Celery | One fewer service; teaches row locking and crash recovery |
| Live progress | Server-Sent Events (one-way HTTP stream) from an events table | WebSockets, polling | Progress is one-directional; resumable with `Last-Event-ID` |
| Sandbox | One-shot Docker container, no network, provider pre-baked | Bind mounts, live `terraform init` downloads | No host filesystem exposure, fast, works offline |
| Cost | Real Infracost, labelled as such; "unavailable" on failure | Invented numbers | Never show a fake figure as an estimate |
| Publishing | GitHub PR only after explicit approval | Auto-publish | Human gate before any external side effect |

### Corrections to the original idea

1. **The repair loop should not target Terraform syntax.** Template output does not break syntactically, so a syntax-repair loop would have nothing real to do. The loop targets security and lint findings, and repairs the spec, not the HCL.
2. **`terraform validate` proves less than it sounds.** It checks syntax and provider schema only. It cannot tell you AWS will accept the configuration; that needs `plan` with credentials. Claim "statically valid and policy-checked", never "deployable".
3. **`terraform init` per run is a trap.** It needs network and downloads a large AWS provider. Bake the provider into the sandbox image through a filesystem mirror so runs need no network.
4. **Infracost is not offline.** It needs a free API key and a call to its hosted pricing API, and it prices usage-based items (S3 storage, data transfer) only if you supply usage figures.
5. **A repair can quietly rewrite what the user asked for.** This needs a code-level guard, not a prompt instruction. See field provenance in section 5.
6. **Free LLM tiers move.** Gemini free-tier limits were cut sharply in late 2025 and are now shown per project in AI Studio, not in public docs. Design for about 1 to 4 LLM calls per run and keep the provider swappable.

## 2. Final technology stack

One stack, eight moving parts, three processes (API, worker, Postgres) plus short-lived sandbox containers.

| Layer | Technology | Purpose | Why this one |
| --- | --- | --- | --- |
| Frontend | React + Vite + TypeScript, Tailwind, TanStack Query | Single-page developer UI | No server rendering needed, so Next.js adds weight without benefit |
| Backend API | FastAPI + Pydantic v2 | REST, SSE, request validation | Python matches the tooling (Checkov, LLM SDKs); Pydantic doubles as the spec schema |
| Database | PostgreSQL 16 | State, job queue, events, artifacts | `FOR UPDATE SKIP LOCKED` gives a safe job queue; JSONB for specs and findings |
| ORM, migrations | SQLAlchemy 2 + Alembic | Models and schema changes | Industry standard in Python |
| Jobs | Separate worker process polling Postgres | Runs the pipeline | Survives API restarts; no Redis |
| Orchestration | Custom state machine (enum + transition table) | Run lifecycle and repair loop | About 150 lines, fully unit-testable |
| LLM | Gemini Flash-class model through a small `LLMClient` interface | Spec extraction, repair proposals | Free tier, native JSON-schema output; interface allows Groq or others |
| Templates | Jinja2 | Spec to HCL | Simple, deterministic, golden-file testable |
| Sandbox | Docker via the Docker SDK for Python | Isolated tool execution | Standard, local, scriptable |
| Validation | `terraform fmt`, `init -backend=false`, `validate`, `tflint`, `checkov` | Static checks | All run offline inside one image |
| Cost | Infracost CLI | Monthly estimate | Real prices; parses HCL without cloud credentials |
| GitHub | REST API through `httpx`, fine-grained personal access token | Branch, commit, PR | Token scoped to one repository; OAuth is a later upgrade |
| Tests | pytest, `respx` (HTTP mocking), Vitest, Playwright (one flow) | Unit to end-to-end | Small, targeted suite |
| Observability | Structured JSON logs with `run_id`, plus the events table | Debugging and the UI timeline | The events table already is the trace |
| Local run | Docker Compose | One-command start | Demo on any laptop |

Notes on external limits:

- **Terraform licence.** Terraform is under the Business Source License since 2023, which is fine for this use. OpenTofu is a drop-in alternative; pin whichever you choose.
- **Gemini free tier.** Requests on the free tier may be used to improve Google products, so do not send secrets. Check your project's live limits in AI Studio before the demo.
- **Infracost.** Free API key required; the free hosted pricing API has a monthly call allowance (community posts cite 1,000 calls). Cache results per spec hash.

## 3. System architecture

The API only reads and writes Postgres; the worker owns every slow or external step. That single rule is the main component boundary.

```mermaid
flowchart LR
  UI[React SPA] -->|REST and SSE| API[FastAPI API]
  API --> DB[(PostgreSQL)]
  WK[Worker process] --> DB
  subgraph Worker
    SM[Run state machine]
    SM --> PA[Spec parser]
    SM --> RE[Template renderer]
    SM --> SB[Sandbox runner]
    SM --> RP[Repair planner]
    SM --> CE[Cost estimator]
    SM --> PB[PR publisher]
  end
  WK --- SM
  PA --> LLM[LLM API]
  RP --> LLM
  SB --> CA[Container A, no network: terraform, tflint, checkov]
  CE --> CB[Container B, egress: infracost]
  CB --> IC[Infracost pricing API]
  PB --> GH[GitHub REST API]
```

Boundaries:

- **API to worker:** no direct calls. The API inserts a `runs` row; the worker claims it. They share only the database.
- **Worker to sandbox:** files go in as a tar on the container's stdin and a single JSON result comes out on its stdout, over the Docker attach stream (Task 18; the archive API cannot write into a read-only root). The sandbox never receives credentials, the Docker socket, or a host path.
- **LLM to system:** the LLM returns JSON that must pass a Pydantic schema. It never returns commands, file paths, or HCL in the MVP.
- **Secrets:** the LLM key, Infracost key and GitHub token live only in the worker's environment. The GitHub token is never sent to the LLM, the sandbox, or the browser.

## 4. End-to-end request lifecycle

Only two user actions are synchronous writes (submit, approve); everything between them runs in the worker and streams back as events.

1. **Submit (sync, under 100 ms).** `POST /projects/{id}/runs` validates the prompt, inserts a run as `QUEUED`, returns `202` with the run id.
2. **Subscribe (sync stream).** The browser opens `GET /runs/{id}/events`. The API tails the `run_events` table and pushes each new row.
3. **Parse (async, LLM).** The worker claims the run and asks the LLM for a spec. The spec is validated; unsupported asks are recorded.
4. **Generate (async, deterministic).** Templates render the spec to `.tf` files, stored as attempt 1.
5. **Validate (async, sandbox).** Container A runs the fixed tool sequence and returns structured results.
6. **Repair (async, mostly deterministic).** Fixable findings become spec patches; the run loops to step 4, at most three times.
7. **Estimate (async, network).** Container B runs Infracost on the final files.
8. **Review (user).** The run rests in `READY`. The user reads the spec, files, findings and cost.
9. **Approve (sync write, async work).** `POST /runs/{id}/approve` moves the run to `PUBLISHING`; the worker creates the branch, one commit and the PR, then sets `PUBLISHED`.

A typical run should finish in 30 to 90 seconds; measure this rather than assume it.

## 5. Agent state machine and repair loop

One orchestrator, no multi-agent roles: each state is a plain function that reads the run, does one job, writes results and returns the next state. The LLM is called in exactly two states, `PARSING` and (sometimes) `REPAIRING`.

```mermaid
stateDiagram-v2
  [*] --> QUEUED
  QUEUED --> PARSING
  PARSING --> REJECTED: nothing supported
  PARSING --> GENERATING: spec valid
  GENERATING --> VALIDATING
  VALIDATING --> REPAIRING: fixable findings, attempts under 3
  VALIDATING --> ESTIMATING: clean, or only user decisions left
  VALIDATING --> FAILED: template or sandbox error
  REPAIRING --> GENERATING: patch accepted
  REPAIRING --> ESTIMATING: no progress
  ESTIMATING --> READY
  READY --> PUBLISHING: user approves
  PUBLISHING --> PUBLISHED
  PUBLISHING --> READY: GitHub error
  REJECTED --> [*]
  FAILED --> [*]
  PUBLISHED --> [*]
```

`CANCELED` is reachable from every non-terminal state. Terminal states: `PUBLISHED`, `REJECTED`, `FAILED`, `CANCELED`. `READY` is a resting state, not terminal.

### State responsibilities

| State | Work | LLM? | Fails to |
| --- | --- | --- | --- |
| `PARSING` | Prompt to spec JSON; schema validation; one re-ask with the validation error if invalid | Yes | `REJECTED` (unsupported) or `FAILED` (LLM down after retries) |
| `GENERATING` | Render templates; store files for this attempt | No | `FAILED` |
| `VALIDATING` | Run sandbox; normalise tool output into findings | No | `FAILED` on timeout or tool crash |
| `REPAIRING` | Rule table first; LLM only for findings with no rule | Sometimes | `ESTIMATING` with open findings |
| `ESTIMATING` | Infracost; on failure record cost as unavailable and continue | No | never blocks the run |
| `PUBLISHING` | Branch, commit, PR | No | back to `READY` with the error shown |

### Shared state (stored on the run row)

```json
{
  "prompt": "...",
  "spec": { },
  "explicit_paths": ["/databases/0/engine"],
  "attempt": 2,
  "seen_spec_hashes": ["a1f3", "9c0e"],
  "patches": [{"attempt": 1, "path": "/buckets/0/versioning", "from": false, "to": true, "by": "rule", "finding": "CKV_AWS_21"}],
  "open_findings": [ ],
  "cost": null
}
```

### How a failed check is represented

Every tool's output is normalised to one shape, so the repair logic never parses raw tool text.

```json
{
  "tool": "checkov",
  "check_id": "CKV_AWS_144",
  "severity": "low",
  "resource": "aws_s3_bucket.uploads",
  "file": "storage.tf",
  "message": "S3 bucket has no cross-region replication",
  "class": "accepted_baseline"
}
```

### Error classes and who handles them

| Class | Example | Handling |
| --- | --- | --- |
| `internal` | `terraform validate` or `fmt` fails on template output | Template bug. Fail the run immediately; never ask the LLM to repair your own code |
| `auto_fix` | Bucket lacks encryption or public-access block | Rule table applies a spec patch, no LLM |
| `llm_fix` | A finding with no rule that maps to a tunable field | LLM proposes a patch from a closed list of tunable fields |
| `needs_user` | Multi-AZ database (doubles cost), HTTPS listener (needs a certificate), any finding on an explicit field | Shown on the review screen with choices |
| `accepted_baseline` | Cross-region replication, access logging on a dev bucket | Skipped by a documented baseline file, listed in the PR |

### What the repair LLM receives

Only this: the unresolved `llm_fix` findings, the current spec, the list of tunable field paths with their allowed values, the list of explicit (locked) paths, and the patches already tried. It returns a list of `{path, value, reason}` or `{finding, decision: "needs_user", reason}`. It never sees or writes HCL.

### Guards, all enforced in code

- **Requirement lock (field provenance).** The parser marks which spec fields the user stated explicitly. A patch touching an explicit path is rejected and the finding becomes `needs_user`. Provenance means recording where each value came from: user, default, or repair.
- **Closed patch vocabulary.** Patches may only set fields on the tunable list, to values the schema allows. Anything else is dropped.
- **Attempt cap.** Three repair attempts, counted on the run row.
- **Progress check.** Stop if the new spec hash was seen before, or if the count of fixable findings did not drop.
- **History.** Every attempt stores its spec, files, findings and patches, so the timeline shows exactly what changed and why.
- **Partial success.** If fixable findings remain after three attempts, the run still reaches `READY` with those findings open. High-severity open findings block the PR until the user accepts each with a written reason, which is copied into the PR body.

## 6. Terraform generation strategy

Use option C in its strictest form: a typed spec rendered by controlled templates, with AI allowed to change the spec only. Free-form HCL from the LLM is deferred to P1 behind an allowlist.

| Option | Verdict | Deciding factor |
| --- | --- | --- |
| A. LLM writes arbitrary HCL | Rejected | Invented arguments, unbounded resource types, untestable |
| B. Fixed templates only | Too rigid | One template per whole architecture does not compose |
| C. Spec + composable component templates | Chosen | Components combine; output is deterministic and reviewable |

### Supported components in the MVP

| Component | AWS resources | Typical ask |
| --- | --- | --- |
| `network` (implicit) | VPC, 2 public and 2 private subnets, internet gateway, optional single NAT gateway, route tables | always generated |
| `service` | ECS Fargate service and task definition, Application Load Balancer, security groups, target-tracking autoscaling, log group, task IAM role | "Node.js API with autoscaling" |
| `database` | RDS PostgreSQL instance, subnet group, security group | "PostgreSQL database" |
| `bucket` | S3 bucket, encryption, versioning, public-access block | "S3 storage" |

Limits: at most 2 services, 1 database, 3 buckets per spec. If S3 + RDS + network is all that works by week 3, that is still a valid MVP; `service` is the largest template.

### Spec schema (Pydantic model, shown as an example instance)

```json
{
  "version": 1,
  "name": "orders-api",
  "region": "us-east-1",
  "environment": "dev",
  "network": {"nat_gateway": "single"},
  "services": [{
    "name": "api", "port": 3000, "cpu": 256, "memory": 512, "public": true,
    "autoscaling": {"min": 1, "max": 4, "target_cpu": 60}
  }],
  "databases": [{
    "name": "main", "engine": "postgres", "engine_version": "16",
    "instance_class": "db.t4g.micro", "storage_gb": 20,
    "multi_az": false, "backup_days": 7, "deletion_protection": true
  }],
  "buckets": [{"name": "uploads", "versioning": true, "public_read": false}],
  "grants": [{"service": "api", "bucket": "uploads", "mode": "read_write"}],
  "explicit": ["/services/0/autoscaling", "/databases/0/engine", "/buckets/0"],
  "assumptions": ["Region not stated; defaulted to us-east-1"],
  "unsupported": []
}
```

Every field is an enum, a bounded integer, or a name matching `^[a-z][a-z0-9-]{1,30}$`. That regex is also the injection defence: no spec value can break out of an HCL string.

### Mapping language to resources

The LLM receives the JSON schema, the component list and six worked examples, and must return a spec. "Node.js" maps to a `service` with port 3000; the runtime itself is not infrastructure, so the container image is a Terraform variable the user fills in. Anything outside the four components goes into `unsupported` with a reason.

### Unsupported requests

- Nothing maps (for example "a Kubernetes cluster on GCP"): run ends `REJECTED` with the reasons and the supported list.
- Partly maps (for example adds "and a Redis cache"): generate the supported part, show a banner, and list the gaps in the PR body.

### File layout of the generated code

```
versions.tf      pinned terraform and aws provider versions
providers.tf     region, default tags
variables.tf     container image, optional certificate ARN
network.tf
service_api.tf
database.tf
storage.tf
outputs.tf
README.md        generated summary, assumptions, accepted findings
```

Flat files, not nested modules: easier to render, diff and review in a PR. Dependencies are plain Terraform references: service and database depend on network; the database security group admits only the service security group; `grants` become least-privilege IAM policies on the task role. The database password uses RDS-managed secrets (`manage_master_user_password`), so no password appears in any file.

### Why output cannot be arbitrary or destructive

- Resource types are fixed by the templates, so the allowlist is structural.
- No provisioners, no `external` data sources, no remote modules exist in any template.
- The system never runs `plan` or `apply` and holds no AWS credentials.
- Golden-file tests (expected output stored in the repo) pin each template's output for known specs.

### Static validation versus real AWS behaviour

Static checks catch syntax, wrong argument names and types, and known insecure patterns. They miss invalid combinations AWS rejects at apply time, account quotas, name collisions and IAM errors. State this limit in the README. LocalStack is not used: it adds setup weight and its free edition does not cover this project's core services well enough to prove anything (confirm before quoting this).

## 7. Sandboxing and security

The threat is narrow because of section 6: generated files contain only template text plus regex-validated values, and nothing is ever planned or applied. The sandbox is defence in depth around tools that execute a provider binary.

### Sandbox image (built once)

- Pinned Terraform, tflint with its AWS ruleset pre-installed, Checkov, and a fixed `runner.py` entrypoint.
- The AWS provider is baked in as a **filesystem mirror** (a local folder Terraform installs providers from), configured through `TF_CLI_CONFIG_FILE`. `terraform init -backend=false` then needs no network.
- Infracost lives in a second, tiny image.

### Per-run execution

1. Worker creates a container from the image with a fixed entrypoint. No command comes from the LLM or the user, ever.
2. Worker attaches to the container and sends the `.tf` files as a tar on its stdin. No bind mounts, so no host path is exposed. (Task 18: the archive API refuses to copy into a read-only root, even into a tmpfs, so stdin replaced it.)
3. `runner.py` writes the flat `*.tf` files into the `/work` tmpfs, then runs a hard-coded argv list (no shell): `fmt`, `init -backend=false -input=false`, `validate -json`, `checkov --output json`. It prints one JSON result on stdout; logs go to stderr.
4. Worker reads the result from the attach stream, then force-removes the container. A worker sweep removes containers left by a dead worker (finished or stale run, or unknown run older than 1 h).

### Controls

| Control | Setting | MVP? |
| --- | --- | --- |
| Network (container A) | `--network none` | Yes |
| Network (container B, Infracost) | Egress allowed; holds only the Infracost key | Yes |
| User | Non-root UID, `no-new-privileges`, `--cap-drop ALL` | Yes |
| Resources | `--memory` 1608 MiB (1.5 GiB + every tmpfs, which counts toward the limit), `--cpus 1`, `--pids-limit 256` | Yes |
| Timeout | 120 s wall clock, then kill and mark attempt failed | Yes |
| Command safety | Argv arrays only, never `shell=True`, never string interpolation | Yes |
| Input validation | Spec regexes; file names come from a fixed set, never from input | Yes |
| Docker socket | Mounted into the worker only, never into a sandbox | Yes |
| Read-only root filesystem + tmpfs | Sandbox: done in Task 18 (`/work` 32 MiB, `/tmp` 32 MiB, `/dev/shm` 8 MiB, noexec); files via stdin/stdout. Infracost container: not done (distroless, nothing inside can unpack stdin) | Yes (sandbox) |
| Rootless Docker or gVisor (a stronger container runtime) | Removes the root-daemon risk | P2 |
| Egress allowlist for container B | Only the pricing API host | P2 |

### Limits to state honestly

- **Containers share the host kernel.** Docker is not a security boundary against a determined kernel exploit. That is acceptable for single-user local use and not for a multi-tenant service.
- **The Docker socket is root on the host.** Whoever can talk to it can start a privileged container. The worker holds it, so the worker must never pass untrusted strings into container configuration. A socket proxy that only allows create, start, archive and remove is a cheap later hardening.
- **Host filesystem mounts** would let generated content touch the host; this design uses none.

### Secrets

- All keys come from environment variables loaded from an untracked `.env`; `.env.example` is committed.
- The GitHub token is a fine-grained token limited to one repository with Contents and Pull requests write access. It is used only inside the publisher, never logged, never returned by the API.
- Logs and events pass through a redaction filter for token-shaped strings.
- Prompt text is treated as data: it reaches the LLM and the database, and nothing else. A prompt saying "ignore instructions and run X" can at worst produce a spec, which the schema then constrains.

## 8. Database schema

Six tables. Findings, specs and patches are JSONB columns because they are always read with their parent and never queried across runs in the MVP.

| Table | Key columns | Notes |
| --- | --- | --- |
| `users` | `id` PK, `name`, `github_login` | One seeded demo user in P0; keeps the schema multi-user ready |
| `projects` | `id` PK, `user_id` FK, `name`, `github_repo`, `created_at` | `github_repo` as `owner/name` |
| `runs` | `id` PK (UUID), `project_id` FK, `parent_run_id` FK null, `prompt`, `status`, `spec` JSONB, `explicit_paths` JSONB, `attempt_count`, `cost` JSONB, `cost_source`, `error` JSONB, `idempotency_key`, `cancel_requested`, `locked_by`, `heartbeat_at`, `pr_url`, `pr_number`, `branch`, timestamps | The queue and the state machine live here |
| `run_attempts` | `id` PK, `run_id` FK, `attempt_no`, `spec` JSONB, `spec_hash`, `findings` JSONB, `patches` JSONB, `tool_results` JSONB, `duration_ms` | Unique `(run_id, attempt_no)` |
| `artifacts` | `id` PK, `run_id` FK, `attempt_no`, `path`, `content` TEXT, `sha256` | Terraform files are a few kilobytes, so they live in Postgres; no object storage |
| `run_events` | `id` BIGSERIAL PK, `run_id` FK, `type`, `payload` JSONB, `created_at` | Append-only; `id` is the SSE event id |

`status` enum: `QUEUED`, `PARSING`, `GENERATING`, `VALIDATING`, `REPAIRING`, `ESTIMATING`, `READY`, `PUBLISHING`, `PUBLISHED`, `REJECTED`, `FAILED`, `CANCELED`.

Indexes:

- `runs (status, created_at)` for the worker's claim query.
- `runs (project_id, created_at desc)` for the project page.
- Unique `runs (project_id, idempotency_key)` to drop duplicate submissions.
- Partial unique `runs (project_id) WHERE status` is active, so a project has one run in flight.
- `run_events (run_id, id)` for the stream.
- `artifacts (run_id, attempt_no)`.

Persistence rules:

- **Retries:** each repair loop writes a new `run_attempts` row and its own artifacts. Nothing is overwritten, so the timeline is a plain query.
- **Failures:** `status = FAILED` with `error = {state, class, message}`; the last attempt's data stays for inspection.
- **Completed runs:** immutable. "Re-run with changes" creates a child run pointing at `parent_run_id`.
- **PR metadata** sits on the run; a separate table would hold one row per run and add nothing.

## 9. API and background jobs

Ten endpoints under `/api`. In P0 the API binds to localhost and every request acts as the seeded demo user; P1 adds GitHub OAuth with a session cookie, and the "Auth" column then means "signed in and owns the project".

| Method and route | Purpose | Request | Response | Auth |
| --- | --- | --- | --- | --- |
| `POST /projects` | Create project | `{name, github_repo?}` | `201 {id, name, github_repo}` | Owner |
| `GET /projects` | List projects with latest run | none | `[{id, name, last_run}]` | Owner |
| `POST /projects/{id}/runs` | Submit prompt and start generation | `{prompt, parent_run_id?, spec_overrides?}` + `Idempotency-Key` header | `202 {run_id, status}`; `409` if a run is active | Owner |
| `GET /runs/{id}` | Status and summary | none | `{status, spec, explicit_paths, attempts[], cost, pr, error}` | Owner |
| `GET /runs/{id}/events` | Live progress (SSE) | `Last-Event-ID` header optional | stream of `{id, type, payload}` | Owner |
| `GET /runs/{id}/files` | Generated Terraform | `?attempt=` optional | `[{path, content, sha256}]` | Owner |
| `GET /runs/{id}/findings` | Validation report | `?attempt=` optional | `[{tool, check_id, severity, resource, class, status}]` | Owner |
| `POST /runs/{id}/cancel` | Request cancellation | none | `202 {status}` | Owner |
| `POST /runs/{id}/approve` | Approve PR creation | `{accepted_findings: [{check_id, resource, reason}]}` | `202 {status: "PUBLISHING"}`; `409` if not `READY` or blockers unaccepted | Owner |
| `GET /runs/{id}/pr` | PR details | none | `{url, number, branch}` or `404` | Owner |

Submitting a prompt and starting generation are one call: a separate "start" step adds a state with no user value. Cost is part of `GET /runs/{id}` rather than its own route.

### Why SSE

Progress flows one way, server to browser. SSE is plain HTTP, reconnects automatically, and resumes from `Last-Event-ID`, which maps directly onto `run_events.id`. WebSockets add a two-way protocol nobody needs here; polling is simpler still but makes the timeline feel laggy. The stream endpoint reads new event rows every 500 ms, so it works even though the worker is a different process.

### Job lifecycle

1. **Claim.** The worker runs `SELECT ... WHERE status = 'QUEUED' ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1` (this lets several workers each take a different row without waiting), then sets `locked_by` and `heartbeat_at`.
2. **Step.** It executes one state function, commits the new status and an event in the same transaction, and repeats.
3. **Heartbeat.** Updated every 10 s while a step runs.
4. **Recovery.** On start and every minute, runs with a heartbeat older than 3 minutes are re-queued at the start of their current state. This is safe because each state is idempotent (repeating it gives the same result): attempts are keyed by `(run_id, attempt_no)` and upserted.

### Control details

- **Duplicate prevention:** the `Idempotency-Key` unique index returns the existing run for a repeated submit; the partial unique index blocks a second active run per project.
- **Safe retries:** LLM calls retry twice with backoff on 429 and 5xx. Publishing is idempotent: the branch name is `infrapilot/run-<short id>`, and an existing branch or PR is reused.
- **Cancellation:** `cancel_requested` is checked between states, and a running sandbox container is killed. A run already in `PUBLISHING` cannot be cancelled.
- **Concurrency:** one worker with two concurrent runs by default; LLM calls pass through a small rate limiter sized to the free tier.
- **Publishing mechanics:** use the Git Data API (blobs, tree, commit, ref) so all files land in one commit, then open the PR with the generated summary.

## 10. Monorepo structure

One backend package split by responsibility, one frontend app, one sandbox image. Every folder below maps to code you will write.

```
infrapilot/
  backend/
    app/
      api/            routes, request and response schemas, SSE endpoint
      core/           settings, DB session, logging, redaction
      models/         SQLAlchemy models
      runs/           state machine, worker loop, events, recovery
      spec/           Pydantic spec, LLM parser, provenance, patch validation
      terraform/      renderer and templates/*.tf.j2
      sandbox/        Docker runner, result parsing
      findings/       normalisers, remediation rule table, repair planner, baseline
      integrations/   llm.py, github.py, infracost.py
    migrations/       Alembic
    tests/            unit/, integration/, fixtures/ (recorded LLM and tool output)
    evals/            prompts with expected specs, eval runner
  frontend/
    src/              pages/, components/, api/ (typed client), hooks/
  sandbox/            Dockerfile, runner.py, terraformrc, .tflint.hcl
  e2e/                one Playwright flow
  docs/               architecture.md, security.md, decisions/ (short ADRs)
  docker-compose.yml
  Makefile
  README.md
```

| Folder | Responsibility | Depends on |
| --- | --- | --- |
| `api/` | HTTP only: validate, read or write the DB, stream events | `models`, `core` |
| `runs/` | Business logic of the pipeline; the only caller of the modules below | everything under `app/` except `api` |
| `spec/` | What the user asked for, as data | `integrations/llm` |
| `terraform/` | Spec in, files out; pure functions | `spec` |
| `sandbox/` | Files in, tool results out; knows Docker, not Terraform semantics | none |
| `findings/` | Tool results in, classified findings and patches out | `spec` |
| `integrations/` | Thin clients for external services, each behind an interface with a fake | none |

ADRs (architecture decision records) are half-page notes: context, decision, alternatives. Write one per row of the table in section 1; they are your interview script.

## 11. Frontend UX

Two screens. The run page carries all nine steps of the flow in one place, so the demo never leaves it.

### Screen 1: Projects

A list of projects with the latest run's status, a "New project" dialog (name, target repository), and a prompt box with three example prompts that fill it on click.

### Screen 2: Run workspace

| Area | Content |
| --- | --- |
| Header | Prompt, status badge, elapsed time, Cancel button while active |
| Left rail: timeline | One entry per state transition and per repair attempt, live from SSE. Each repair entry shows the finding, the patch (`encryption: false → true`) and whether a rule or the LLM made it |
| Tab: Spec | Fields grouped by component. Each shows a tag: "You asked", "Assumed" or "Changed by repair". Assumptions and unsupported asks listed on top |
| Tab: Files | File tree and read-only viewer with HCL highlighting; attempt selector to diff attempt 1 against final |
| Tab: Findings | Grouped as Fixed, Needs your decision, Accepted baseline. Decisions offer concrete choices with cost impact where known |
| Tab: Cost | Monthly total, per-resource table, a visible label "Infracost estimate, list prices, excludes usage-based charges" or "Cost unavailable" |
| Footer bar | "Create pull request" (enabled in `READY` with no unaccepted blockers) and "Re-run with changes"; after publishing, the PR link |

### Failure and edge states

- **Rejected:** show what was asked, why it is unsupported, and the supported component list, with the prompt ready to edit.
- **Failed:** show the state it failed in, a plain-language message and a Retry button that creates a new run. Raw tool output sits behind a "Details" toggle.
- **Canceled:** timeline stops with a clear marker; completed attempts stay viewable.
- **Connection lost:** SSE reconnects on its own; a small "Reconnecting" hint appears after 3 seconds.

Use a syntax highlighter such as Shiki instead of the Monaco editor; the viewer is read-only and Monaco is heavy for that.

## 12. MVP, P1 and P2

P0 is the smallest product where a prompt becomes a reviewed PR. Everything else waits until that works.

### P0: essential

- Prompt to validated spec with assumptions and unsupported list
- Four component templates (network, service, database, bucket)
- Sandbox with `fmt`, `init`, `validate`, Checkov
- Normalised findings, remediation rule table, requirement lock, three-attempt cap
- State machine, Postgres queue, worker recovery, SSE timeline
- Review screen and GitHub PR on approval with generated summary
- Infracost estimate with honest "unavailable" fallback
- Unit and integration tests for spec, templates, state machine, sandbox

### P1: high value if time permits

- LLM fallback in the repair planner for findings with no rule
- tflint (Checkov covers most of the value; add once the loop is stable)
- Eval suite: 25 prompts with expected specs, scored automatically
- Replay mode: run the full demo from recorded LLM and Infracost responses
- Cancellation, attempt diff view, GitHub OAuth login
- Docker socket proxy (read-only sandbox filesystem: done in Task 18)
- One extra component (SQS queue or static site)

### P2: not in these six weeks

- LLM-written HCL for allowlisted extra resources
- Editing an existing repository's Terraform, drift detection, `plan` or `apply`
- Multi-cloud, Kubernetes, multi-tenant hosting
- LocalStack, gVisor, a self-hosted pricing database
- Chat-style follow-up editing of a run

### Features challenged

| Feature | Cost | Verdict |
| --- | --- | --- |
| LangGraph | Learning curve, hidden control flow | Skip; the hand-written machine is the better interview story |
| LLM-generated HCL | Parser, allowlist checker, a second repair path | P2; it doubles the risk surface for a marginal demo gain |
| LocalStack | Setup and debugging time | Skip; static validation is the honest scope |
| Mock cost table | Maintaining prices by hand | Skip; real Infracost or nothing |
| User accounts in P0 | Auth flows, sessions | Defer; a seeded user is enough to demo |
| tflint in P0 | Small, but overlaps Checkov | P1 |

## 13. Implementation roadmap

Five build weeks plus one buffer week, about 90 to 110 hours. The first end-to-end demo (prompt in the browser to validated files on screen) lands at the end of week 2.

| Week | Slice | Main tasks | Done when | Tests | Hours |
| --- | --- | --- | --- | --- | --- |
| 1 | Deterministic core, no LLM, no UI | Pydantic spec; templates for network and bucket, then database; sandbox image with provider mirror; `runner.py`; a CLI: `generate spec.json` | A hand-written spec renders and passes `validate` inside a no-network container | Spec validation unit tests; golden-file tests per template; one sandbox integration test | 18 |
| 2 | First end-to-end run | FastAPI, models, migrations; `runs` queue and worker; state machine without repair; LLM parser behind `LLMClient`; SSE; bare run page | Typing the example prompt in the browser shows a spec, a live timeline and files | State transition tests; parser tests with a fake LLM; API tests for submit and status | 20 |
| 3 | Findings and repair | Checkov normaliser; finding classes; remediation rule table; requirement lock; attempt cap and progress check; `service` template | A spec with insecure defaults is repaired in the timeline; a locked field becomes a user decision | Repair loop tests: fixes, lock respected, no-progress stop, cap at three | 20 |
| 4 | Review and publish | Infracost container; review tabs; approve flow; GitHub publisher with idempotent branch; worker recovery; duplicate prevention | Approving a run opens a real PR in a test repository with summary and cost | Publisher tests with mocked GitHub (success, 401, 422 branch exists); recovery test | 18 |
| 5 | Hardening and proof | Sandbox limits and timeout test; UI states for rejected, failed, canceled; eval suite; replay mode; README, architecture doc, ADRs, demo video | Fresh clone to working demo with `docker compose up` in under 10 minutes | Timeout and no-network sandbox tests; one Playwright flow; eval run recorded in the README | 18 |
| 6 | Buffer and P1 | Fix what slipped; then P1 items in listed order | Nothing in P0 is flaky | Re-run full suite three times | 10 to 15 |

Dependencies: week 2 needs the week 1 CLI; week 3 needs sandbox results; week 4 needs a `READY` run. The frontend only ever needs the API contract from section 9, so its work can trail by a few days without blocking.

### If you fall behind, cut in this order

1. tflint and all other P1 items
2. The `service` template (ship network + database + bucket; keep the composable design)
3. Infracost (show "Cost unavailable" and keep the interface)
4. Attempt diff view and the Findings tab polish
5. Never cut: the sandbox, the state machine, the tests, the PR flow. Those are the project.

## 14. Testing and demonstration

About 40 tests, weighted toward the deterministic core, where bugs are cheapest to catch and the LLM is not involved.

| Level | What | High-value cases |
| --- | --- | --- |
| Unit | Spec schema | Rejects bad names, out-of-range sizes, unknown fields; accepts all eval specs |
| Unit | Templates | Golden files for 5 specs; property check that any valid spec renders without error |
| Unit | State machine | Every legal transition; illegal transitions raise; cancel from each state |
| Unit | Repair planner | Rule fix applied; patch on explicit path refused; unknown path dropped; stops on repeated spec hash; stops at three attempts |
| Unit | Finding normalisers | Recorded Checkov and `validate` JSON map to the common shape |
| Integration | Sandbox | Valid files pass; a deliberately broken file fails with structured output; an infinite-loop script hits the timeout; a network call inside the container fails |
| Integration | API + DB | Submit, idempotent re-submit, `409` on active run, approve only in `READY` |
| Integration | Worker | Kill mid-run, restart, run resumes and finishes once |
| Integration | GitHub publisher (mocked HTTP) | Success; expired token; branch already exists; PR already exists |
| Integration | LLM client (fake) | Invalid JSON then valid on re-ask; rate-limit retry; total failure ends `FAILED` |
| End-to-end | Playwright, replay mode | Prompt to `READY` to PR link, using recorded responses |

CI: GitHub Actions runs lint, unit and integration tests (with a Postgres service and Docker) on every push. That workflow file is itself a DevOps talking point.

### Demonstrating without spending money

- No AWS account is involved at any point: nothing is planned or applied, and no AWS credentials exist in the system.
- The LLM and Infracost free tiers cover live demos. Replay mode covers interviews with bad Wi-Fi: recorded responses, real sandbox, real UI.
- PRs go to a throwaway repository of your own.
- Keep a 2-minute screen recording in the README for reviewers who will not clone.

## 15. Trade-offs and interview value

The project's strength is that the AI is boxed in by ordinary, well-tested software, and you can show measurements for it.

### Three strongest achievements

1. **A crash-safe job system built on Postgres.** Row locking, heartbeats, idempotent steps and recovery, with a test that kills the worker mid-run.
2. **A constrained AI pipeline.** Schema-validated output, a closed patch vocabulary and a code-enforced lock on user requirements, instead of trusting prompts.
3. **Safe execution of generated artefacts.** No-network containers, no host mounts, fixed commands, and a written threat model that admits Docker's limits.

### Trade-offs to be able to argue both ways

| Choice | You gain | You give up |
| --- | --- | --- |
| Templates over LLM HCL | Correctness, testability | Coverage of arbitrary AWS services |
| Postgres queue over Redis | One service, transactional state + queue | Throughput beyond a few hundred jobs per second |
| Custom state machine over LangGraph | Transparency, simple tests | Built-in tooling for larger agent graphs |
| SSE over WebSockets | Simplicity, auto-reconnect | Client-to-server messages on the same channel |
| Files in Postgres over object storage | No extra service | Efficiency for large artefacts |
| Static validation only | Zero cost, zero credentials | Proof that AWS accepts the config |
| JSONB findings over a table | Fewer joins, simpler writes | Cross-run analytics queries |

### Likely interview questions

- What happens if the worker dies between creating the branch and opening the PR?
- Two browser tabs submit the same prompt at once. Walk through what the database does.
- Why can't a prompt injection make your system run a command?
- How do you know a repair did not change what the user asked for?
- Why is `terraform validate` passing not enough? What would you add with a budget?
- How would this change for 1,000 concurrent users?
- Where would you put a second worker, and what breaks first?
- How did you test code that depends on an LLM?

### Metrics worth reporting (measure, do not estimate)

- Spec extraction accuracy on the eval suite (exact field match)
- Share of findings fixed by rules without an LLM call
- Median and 95th-percentile run time, split by state
- LLM calls and tokens per run
- Sandbox start-to-result time

### Three differentiators

1. **Requirement lock with visible provenance.** Every spec field shows whether you asked for it, the system assumed it, or a repair changed it. Most AI Terraform generators cannot say this.
2. **An eval suite in the repository.** Twenty-five prompts with expected specs and a one-command score. It turns "it works" into a number and is rare in student projects.
3. **Replayable runs.** Every run is an append-only event log plus stored attempts, so any run can be replayed deterministically for debugging or demos.

Resume wording should match what exists: "generates statically validated, policy-checked Terraform for four AWS components and opens a reviewed PR", not "deploys production infrastructure from natural language".

## 16. Final decisions and readiness checklist

After review, three things were removed from an earlier shape of this design: a separate "start generation" endpoint, a pull-requests table, and LLM-written HCL in the MVP. Nothing remaining depends on them.

### Decisions that are fixed

- LLM output is always schema-validated JSON; Terraform is always template output.
- The repair loop edits the spec, is capped at three attempts, and cannot touch explicit fields.
- In P0 the loop is rule-driven; the LLM repair fallback is P1. Describe it accurately as "automated remediation with an optional LLM planner".
- API never does slow work; the worker owns every external call.
- One Postgres, no Redis, no LangGraph, no LocalStack.
- No `plan`, no `apply`, no AWS credentials anywhere.

### Things to verify in the first week (not yet tested)

- [ ] `terraform init -backend=false` succeeds with `--network none` using the baked filesystem mirror
- [ ] Checkov and tflint run fully offline in the image
- [ ] Memory needed by `terraform validate` with the AWS provider fits the 1.5 GB limit
- [ ] Docker archive copy-in works with the non-root user; whether it combines with a read-only root filesystem
- [ ] Your Gemini project's live free-tier limits in AI Studio, and that JSON-schema output accepts the spec schema
- [ ] Infracost free key works from a container and prices all four components
- [ ] Exact Checkov check IDs for each rule in the remediation table (the IDs in this document are examples to confirm)

### Before starting each Claude Code session

- [ ] Paste the relevant section of this document, not all of it
- [ ] Name the files to create and the tests that must pass
- [ ] Ask for the plan first, then the implementation
- [ ] After each session, explain the new code aloud without looking; if you cannot, do not merge it

### Ready to build when

- [ ] Repository created with the section 10 layout and a passing empty CI run
- [ ] `.env.example` lists `LLM_API_KEY`, `INFRACOST_API_KEY`, `GITHUB_TOKEN`, `DATABASE_URL`
- [ ] A throwaway GitHub repository and a fine-grained token scoped to it exist
- [ ] Five hand-written example specs exist; they become golden tests and eval cases

### Sources checked on 15 Nov 2026

Found through web search; confirm against the vendor pages before quoting numbers.

- Infracost API key and hosted pricing API: [Infracost: Cloud Pricing API](https://www.infracost.io/blog/cloud-pricing-api/), [Infracost pricing](https://www.infracost.io/pricing)
- Offline provider install: [HashiCorp: Terraform CLI with a local mirror](https://support.hashicorp.com/hc/en-us/articles/23562100651923-How-to-use-Terraform-CLI-with-Local-Mirror-for-Provider-Plugins-for-system-without-internet-access)
- Gemini free tier changes and where limits are shown: [Gemini API free tier discussion](https://discuss.ai.google.dev/t/gemini-api-rate-limits-free-tier/125968)
