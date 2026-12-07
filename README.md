# InfraPilot

InfraPilot turns a plain-English request into reviewed Terraform (infrastructure-as-code files) and a GitHub pull request, with security checks and a human approval step.

## Demo

TODO: demo video link

## What it does

1. **Submit a request.** You pick a project and type what you want (for example, an S3 bucket and a PostgreSQL database). The API rejects obvious secrets immediately and saves the run as `QUEUED` with an idempotency key (a token that prevents duplicate runs on retries).
2. **Parse to typed JSON.** A background worker claims the run from PostgreSQL and asks Google Gemini to fill in an `InfraSpec` (a strict JSON schema validated by Pydantic). The LLM never writes Terraform code, and unsupported requests end `REJECTED` with reasons.
3. **Render Terraform templates.** Jinja2 (a Python templating engine) converts the validated spec into flat `.tf` files for the supported AWS components: a VPC network, up to 2 ECS Fargate services, 1 PostgreSQL RDS database, and up to 3 S3 buckets.
4. **Check in an isolated sandbox.** The worker streams the `.tf` files into a locked-down Docker container with no network access and a read-only root filesystem. The container runs `terraform fmt`, `terraform init`, `terraform validate`, and Checkov (a static security scanner) and returns one JSON report.
5. **Repair safe findings.** A rule table maps fixable Checkov findings into spec patches (never editing `.tf` files directly). A code-enforced lock blocks any patch on a field you explicitly asked for, turning it into your decision instead. The repair loop runs up to 3 attempts and stops early if there is no progress or a spec repeats.
6. **Estimate monthly cost.** A separate Infracost (cloud cost estimation) container prices the final `.tf` files, reusing cached estimates for identical file sets for 24 hours. If Infracost fails or no API key is set, the run records cost as unavailable and still finishes as `READY`.
7. **Review and approve.** The web UI streams progress live over SSE (Server-Sent Events, a one-way HTTP update stream), shows which spec fields were asked vs. assumed vs. repaired, and displays files, findings, and cost. To approve, you must write a reason for every open finding that is not in the accepted baseline.
8. **Open a pull request.** After approval, the worker builds a `README.md` for the stack and uses the GitHub Git Data API to push one commit under `infra/<project-slug>-<project-id>/` on branch `infrapilot/run-<12-hex>` and open (or reuse) a pull request.

## Architecture

```mermaid
flowchart LR
  Browser["Browser (React UI)"] -->|REST and SSE| API["API (FastAPI)"]
  API --> DB[("PostgreSQL (state, files, queue)")]
  Worker["Worker (state machine)"] --> DB
  Worker -->|Spec JSON only| LLM["Gemini API"]
  Worker -->|Tar on stdin| Sandbox["Sandbox container (Terraform + Checkov)"]
  Worker -->|Archive API| Cost["Cost container (Infracost v0.10)"]
  Cost --> Pricing["Infracost Pricing API"]
  Worker -->|After approval| GitHub["GitHub REST API"]
```

The API only reads and writes PostgreSQL. The worker handles every slow or external step, and the two communicate only through database rows. See [docs/architecture.md](docs/architecture.md) for the full design, database tables, and state transitions.

## Key engineering decisions

- **Templates write Terraform, never the LLM.** The model returns strict JSON (`InfraSpec`), and Jinja2 templates generate deterministic `.tf` files so arbitrary resource types, provisioners, and HCL injection are impossible by construction ([ADR 0001](docs/adr/0001-templates-not-llm-hcl.md), [ADR 0007](docs/adr/0007-llm-validation-and-model.md)).
- **Read-only sandbox with stdin/stdout transfer.** The sandbox runs with no network, non-root user `10001`, dropped Linux capabilities, 1608 MiB memory limit, 120 s timeout, and size-limited `tmpfs` (in-memory writable mounts). Files stream in as a tar on stdin and results return on stdout with zero host mounts ([ADR 0006](docs/adr/0006-read-only-sandbox-stdin-transfer.md)).
- **PostgreSQL as the job queue and state machine.** A custom Python state machine enforces every status move in one transaction alongside `run_events`. Workers claim jobs with `SELECT ... FOR UPDATE SKIP LOCKED` and maintain 10 s heartbeats; stale runs (180 s) recover up to 3 times ([ADR 0003](docs/adr/0003-postgres-job-queue.md), [ADR 0004](docs/adr/0004-custom-state-machine.md)).
- **Spec-level repair loop with a requirement lock.** Repairs patch the JSON spec through a closed `TUNABLE` allowlist and never touch user-stated JSON pointers (`explicit`), stopping on a 3-attempt cap, cycle, or no progress ([ADR 0002](docs/adr/0002-repairs-patch-the-spec.md), [ADR 0008](docs/adr/0008-repair-lock.md)).
- **Written approval gate and honest cost fallback.** Every open non-baseline finding blocks PR creation until a human enters a written reason stored with the run and PR body ([ADR 0009](docs/adr/0009-approval-gate.md)). Cost failures never block a run ([ADR 0010](docs/adr/0010-infracost-v0-10.md)).
- **SSE progress and atomic GitHub commits.** The UI resumes live events using `Last-Event-ID` ([ADR 0005](docs/adr/0005-sse-for-progress.md)). Publishing creates one atomic tree/commit in a project-scoped folder, preserving user-added files ([ADR 0011](docs/adr/0011-github-git-data-api-and-folder-rule.md)).

## Security

- **Prompt secret guard and key isolation.** Both the API on submit and the worker before calling Gemini reject prompts matching obvious secret patterns (AWS access key IDs, private keys, GitHub tokens, and inline `password`/`secret` assignments). External keys exist only in the worker environment as Pydantic `SecretStr` values; neither the API nor the browser receives them.
- **Prompt-injection containment.** User prompts are wrapped in `<user_request>` tags with inner tags neutralized, treated strictly as data, and checked against Pydantic field types, bounds, and regex rules (`^[a-z][a-z0-9-]{1,30}$`).
- **Isolated sandbox execution.** Validation containers run with `--network none`, a read-only root filesystem, `--cap-drop ALL`, `no-new-privileges`, fixed command arrays (never a shell), and a baked AWS provider mirror so `terraform init` works offline.
- **Least-privilege generated AWS resources.** ECS tasks and RDS instances sit in private subnets, RDS uses `manage_master_user_password` (no passwords in `.tf` files or Terraform state), database security groups accept traffic only from service security groups, and S3 grants create scoped IAM policies.
- **Production-only policy escalation.** When `environment` is `prod`, public load balancers without WAF (web application firewall) or ALB access logs escalate from accepted baseline to `needs_user` blockers requiring explicit written approval.
- **Out of scope:** InfraPilot never runs `terraform plan` or `apply` and holds no AWS credentials. There is no user login (single seeded demo user), and the worker's Docker socket mount is root-equivalent on the host, so it must only run on a trusted host.

## Tech stack

| Area | Technology | Why it was chosen |
|---|---|---|
| Frontend | React 19, TypeScript, Vite 8, Tailwind 4, TanStack Query 5 | Static SPA with generated OpenAPI types |
| Backend API | FastAPI, Pydantic v2 | Typed HTTP routes, SSE, and spec validation |
| Database and queue | PostgreSQL 16, SQLAlchemy 2, Alembic | Transactional state, JSONB storage, `SKIP LOCKED` queue |
| Worker orchestration | Custom Python worker and state machine | Explicit transitions and crash recovery without a broker |
| LLM parsing | Google Gemini (`gemini-3.6-flash`) via `google-genai` | Native JSON-schema mode behind a swappable interface |
| Terraform and checks | Jinja2, Terraform 1.17.2 (AWS provider 6.74.0), Checkov | Deterministic HCL output and offline static checks |
| Cost estimation | Infracost v0.10.54 CLI | Real pricing from HCL without AWS credentials |
| GitHub publishing | `httpx` + GitHub REST / Git Data API | Single-commit branches without cloning repos |
| Containers and tests | Docker Compose, pytest, Vitest, Playwright, Ruff | One-command local stack and automated verification |

## Quick start

### Option 1: Docker Compose demo (recommended, no API keys needed)

Requires Docker with Compose v2. It starts in **replay mode** (`REPLAY_MODE=1`): Gemini and Infracost use recorded responses and publishing produces a fake PR link (`https://replay.invalid/...`), while the sandbox, repair loop, and approval gate run for real.

```bash
git clone https://github.com/adityaj1706/infrapilot.git
cd infrapilot
docker compose up
```

Open `http://localhost:8080`, create a project, click an example prompt, and submit.

- **Verified timing:** On an Apple Silicon Mac with an empty Docker build cache, going from `git clone` to a `READY` run took **2.5 minutes** of active time (subsequent starts take seconds).
- **Linux hosts:** Pass the host Docker socket group ID so the non-root worker can reach Docker:
  `DOCKER_GID=$(stat -c %g /var/run/docker.sock) docker compose up`
- **If `.env` sets `GITHUB_TOKEN`:** The replay worker refuses to start so a replayed run cannot publish for real. Run `GITHUB_TOKEN= docker compose up` or switch to real mode below.
- **Smoke check:** Run `make demo-smoke` against a running Compose stack to submit a replay run and wait for `READY`.

### Option 2: Real mode (live Gemini, Infracost, and GitHub)

Copy `.env.example` to `.env`, add your keys, and restart the worker:

```bash
REPLAY_MODE=0
LLM_API_KEY=...          # Google AI Studio Gemini key
INFRACOST_API_KEY=...    # optional: Infracost CLI v0.1 token
GITHUB_TOKEN=...         # optional: fine-grained token for one throwaway repo (Contents + Pull requests)
```

```bash
docker compose up -d worker
```

### Option 3: Local development (without Compose for app services)

Requires Python 3.11+, Node 22.22+, and Docker. Copy `.env.example` to `.env` first.

```bash
make install && make db && make migrate && make seed   # one-time setup
make sandbox && make infracost                         # build tool images (prefix sandbox with DOCKER_DEFAULT_PLATFORM=linux/amd64 on Apple Silicon)
make api                                               # terminal 1: FastAPI on 127.0.0.1:8000
cd backend && .venv/bin/python -m app.runs.worker      # terminal 2: worker process
make web                                               # terminal 3: Vite dev server on localhost:5173
```

Render and sandbox-check a single spec file from the command line:

```bash
cd backend && .venv/bin/python -m app.cli generate tests/fixtures/specs/shop-data.json --out ../out/shop-data
```

## Testing and quality

| Suite | Command | Count | What it checks |
|---|---|---|---|
| Backend unit | `make test` | 896 | Spec schema, templates, state machine, repair planner, API logic |
| Backend database | `make test-db` | 180 | Postgres constraints, idempotency, worker leasing, cascade delete |
| Docker integration | `make test-integration` | 49 | Real sandbox limits, no-network check, Checkov rule liveness, Infracost |
| Acceptance | `make test-acceptance` | 4 | Mid-run worker `SIGKILL` recovery, cost estimate, container cleanup |
| Live external (manual) | `make test-llm`, `make test-github` | 2 | 1 live Gemini call and 1 live PR lifecycle (not in CI) |
| Frontend unit | `cd frontend && npm test` | 126 | Approval rules, finding grouping, spec tags, timeline formatting |
| End-to-end | `make test-e2e` | 7 | Playwright Chromium tests against real API, Postgres, sandbox, and replay worker |

CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs 5 jobs on pushes and pull requests: `lint-and-test` (Ruff + unit tests), `db` (Postgres tests), `frontend` (OpenAPI type freshness via `make api-types`, TypeScript, ESLint, Vitest, Vite build), `docker` (Docker integration, acceptance, and Playwright E2E), and `compose` (`docker compose up` + `make demo-smoke`).

## Evaluation results

`make eval` runs 12 prompts in [backend/evals/cases.json](backend/evals/cases.json) against the live Gemini API using exact-match checks on outcome, component counts, field values, and `explicit` pointers (never run in CI).

| Run | Model | Result | Notes |
|---|---|---|---|
| Runs 1–3 (2026-12-01) | `gemini-3.5-flash-lite` | 103–105 / 112 checks (92.0%–93.8%) | Replaced 3 of 6 stated insecure values with secure defaults in every run |
| Run 4 (2026-12-01) | `gemini-3.6-flash` (default) | 112 / 112 checks (100%, 12/12 cases) | Replaced 0 of 6 stated insecure values |
| Latest partial run (2026-12-06) | `gemini-3.6-flash` | 91 / 92 checks over 10 completed cases (9/10 cases) | **2 cases did not run** (`public-no-versioning`, `throwaway-db`) after 429 rate limits hit the 20-call cap |

Note on reporting: the saved 2026-12-06 results file predates the `NOT RUN` reporting update in `backend/evals/run.py`, so its raw `overall` block counts the two unrun cases as 0 (showing 91 / 112, 81.2%). Separating unrun cases yields 91 / 92 checks on completed cases, with a full rerun using the 12 s default call spacing still pending. The one real miss in that run turned an explicit `encryption: false` bucket request back to `true`, confirming that the model can still silently override a user-stated insecure value.

## Known limitations

- **Static validation only:** InfraPilot does not run `terraform plan` or `apply` and holds no AWS credentials, so it cannot verify AWS account quotas, IAM runtime permissions, region support, or global S3 bucket name collisions.
- **Writable Infracost container root:** Unlike the sandbox, the Infracost container runs with a writable root filesystem because it uses a minimal distroless image without a helper binary to unpack tar input from stdin ([ADR 0010](docs/adr/0010-infracost-v0-10.md)).
- **Cancellation waits for the sandbox step:** Requesting cancel during `VALIDATING` marks the run `cancel_requested` and commits `CANCELED` once the container returns, rather than killing the container immediately.
- **Provenance tags trust `explicit` pointers:** The "You asked" UI tag catches dropped pointers, not a field whose value Gemini changed while still listing its pointer ([ADR 0007](docs/adr/0007-llm-validation-and-model.md)).
- **Other scoped gaps:** Single seeded demo user (no authentication), no LLM repair for unknown `llm_fix` checks (they stay open for human acceptance), no global regex log-redaction filter beyond `SecretStr` and tool error scrubbing, and backend Docker dependencies resolve from `pyproject.toml` ranges rather than a lock file (sandbox Checkov and frontend npm packages are locked).

## Project structure

```text
backend/        FastAPI API, Postgres models, worker state machine, Jinja2 templates, evals
frontend/       React + TypeScript + Vite run workspace and Playwright E2E tests
sandbox/        Hardened Docker image and entrypoint for offline Terraform and Checkov
infracost/      Docker image wrapping the Infracost v0.10.54 binary
docs/           Architecture reference, original blueprint, and 11 ADRs
scripts/        End-to-end Docker Compose smoke check script
docker-compose.yml  Full local stack (db, migrate, api, worker, web, tool image checks)
Makefile        Shortcuts for local dev, image builds, OpenAPI type generation, and tests
```

## Glossary

- **Terraform:** Tool that creates and updates cloud resources from declarative `.tf` text files.
- **HCL:** HashiCorp Configuration Language, the syntax used inside `.tf` Terraform files.
- **Jinja2:** Python templating library that fills fixed text templates with structured variables.
- **Sandbox:** Isolated Docker container with no network or host access for untrusted execution.
- **Checkov:** Static analysis scanner that checks Terraform files for security and policy issues.
- **Infracost:** CLI tool that estimates monthly cloud bills directly from Terraform files.
- **Idempotency:** Property where repeating the same API call produces the same single result.
- **SSE (Server-Sent Events):** One-way HTTP stream that pushes live server updates to a browser.
- **Terraform state:** Record Terraform keeps of real cloud resources it created and manages.
- **ADR (Architecture Decision Record):** Short document capturing a technical choice, rejected options, and trade-offs.
- **Pydantic:** Python library that validates JSON data against strict typed schemas.
- **tmpfs:** Size-limited writable filesystem stored in container memory instead of host disk.
- **Replay mode:** Offline demo mode using recorded Gemini and Infracost outputs with real checks.

## Documentation links

- [Architecture guide](docs/architecture.md)
- [Architecture Decision Records (ADRs)](docs/adr/README.md)
- [Original design blueprint](docs/blueprint.md)
- [Parser evaluation guide](backend/evals/README.md)
- [Agent rules and system invariants](CLAUDE.md)
