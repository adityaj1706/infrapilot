# InfraPilot

Describe the AWS infrastructure you want in plain English, and InfraPilot turns
it into Terraform that has been validated and policy-checked, then opens a GitHub
pull request once a person has approved it. An LLM only translates your request
into a small typed spec (strict JSON, checked by Pydantic). Tested Jinja2
templates write every line of Terraform. A sandbox with no network runs
`terraform validate` and Checkov on it. A rule table repairs what it safely can by
changing the spec, never the `.tf` files, and never a value you asked for.
Infracost prices the result. Nothing is ever planned or applied, and the system
holds no AWS credentials.

> Demo video: _coming soon_ (link to be added).

```mermaid
flowchart LR
  B[Browser<br/>React run page] -->|REST + SSE| API[API<br/>FastAPI]
  API --> DB[(PostgreSQL<br/>runs, events, files,<br/>job queue)]
  W[Worker<br/>state machine] --> DB
  W -->|spec JSON only| LLM[Gemini]
  W -->|Docker socket| SB[Sandbox container<br/>terraform + checkov<br/>no network, read-only]
  W -->|Docker socket| IC[Cost container<br/>Infracost v0.10]
  IC --> PR[Infracost pricing API]
  W -->|after approval| GH[GitHub REST API<br/>branch, commit, PR]
```

The API only reads and writes the database. The worker does every slow or
external step. The two share nothing but PostgreSQL.
Details: [docs/architecture.md](docs/architecture.md); decisions:
[docs/adr/](docs/adr/README.md).

## Quick start (Docker only)

Needs Docker with Compose v2 (Docker Desktop, or Docker Engine on Linux).

```
git clone https://github.com/adityaj1706/infrapilot.git
cd infrapilot
docker compose up
```

Open http://localhost:8080, create a project, click an example prompt and
Submit. The first `up` builds five images. On an Apple Silicon Mac with an empty
build cache, clone to a READY run took **2.5 minutes** of active time
(see [Fresh-clone timing](#fresh-clone-timing)). Later starts take seconds.

This runs in **replay mode**: the worker uses a recorded Gemini answer and a
recorded Infracost report, and "publishing" makes a fake PR link
(`https://replay.invalid/...`). The sandbox, the repair loop, the findings and
the approval gate are all real. Every replayed run carries a banner. No keys are
needed.

| Service | What it is | Port (localhost only) |
|---|---|---|
| `db` | PostgreSQL 16 | 5432 (`DB_PORT`) |
| `migrate` | one-shot: `alembic upgrade head`, then the demo user | n/a |
| `api` | FastAPI; no secrets, no Docker socket | 8000 (`API_PORT`) |
| `worker` | the pipeline; **the only service with the Docker socket and keys** | n/a |
| `web` | the built frontend, served by nginx | 8080 |
| `sandbox-image`, `infracost-image` | build the two tool images, print their versions, exit | n/a |

- Check a running demo end to end: `make demo-smoke` (submits a replay run and
  waits for READY; CI runs the same script in its `compose` job).
- After pulling new code: `docker compose up --build`. Start over with an empty
  database: `docker compose down -v`.
- On Apple Silicon the sandbox image builds and runs as `linux/amd64` under
  emulation. Compose sets that, so no prefix is needed.
- On Linux, give the worker the Docker socket's group:
  `DOCKER_GID=$(stat -c %g /var/run/docker.sock) docker compose up`.
  (Docker Desktop's socket is owned by group 0, the default.)
- **If your `.env` sets `GITHUB_TOKEN`**, the replay worker refuses to start,
  so a replayed run can never publish for real. Either use real mode (below) or
  start with `GITHUB_TOKEN= docker compose up`.

### Real mode

Put these in `.env` at the repo root (compose reads it). Each key goes only to
the worker:

```
REPLAY_MODE=0
LLM_API_KEY=...          # Gemini key from Google AI Studio (free tier)
INFRACOST_API_KEY=...    # optional: the dashboard's "CLI v0.1 token"
GITHUB_TOKEN=...         # optional: fine-grained, ONE throwaway repo, Contents + Pull requests
```

Then run `docker compose up -d worker` again. Without `INFRACOST_API_KEY`, runs show
"Cost unavailable". Without `GITHUB_TOKEN`, an approved run returns to READY
with "GitHub token not configured". `.env.example` lists every setting.

## Development setup

For working on the code: Python 3.11+, Node 22.22+ (CI uses `frontend/.nvmrc`: 26), Docker.
Copy `.env.example` to `.env` first.

```
make install && make db && make migrate && make seed   # once
make sandbox infracost                                 # the two tool images
make api                                               # 1: API on http://127.0.0.1:8000
cd backend && .venv/bin/python -m app.runs.worker      # 2: worker
make web                                               # 3: Vite dev server on http://localhost:5173
```

On Apple Silicon, build the sandbox with `DOCKER_DEFAULT_PLATFORM=linux/amd64 make sandbox`
(the provider mirror in the image is `linux_amd64` only).

| Command | What it runs |
|---|---|
| `make test` | unit tests (no Docker, no network) |
| `make lint` | ruff |
| `make test-db` | PostgreSQL tests (needs `make db`) |
| `make test-integration` | sandbox and cost-container tests against real Docker |
| `make test-acceptance` | worker crash/recovery and cost tests (Docker + PostgreSQL) |
| `make test-e2e` | Playwright: replay worker, real API, sandbox and PostgreSQL |
| `make demo-smoke` | checks a running `docker compose up` demo |
| `make api-types` | regenerate the frontend's API types from OpenAPI (CI checks them) |
| `make eval` | parser evals against the real Gemini API (not in CI) |
| `make test-llm`, `make test-github` | one live Gemini call; one real PR in the sandbox repo (not in CI) |

Frontend checks: `cd frontend && npm run typecheck && npm run lint && npm test && npm run build`.

Render and validate a spec without the web app (needs `make sandbox`):

```
cd backend
.venv/bin/python -m app.cli generate tests/fixtures/specs/shop-data.json --out ../out/shop-data
```

Exit codes and output: [docs/architecture.md](docs/architecture.md#command-line-tool).

## How a run works

1. **Submit.** `POST /api/projects/{id}/runs` stores the prompt as a `QUEUED`
   run (with an `Idempotency-Key`; one active run per project) and returns 202.
   A prompt that contains an obvious secret is refused with 422.
2. **Parse.** The worker claims the run (`FOR UPDATE SKIP LOCKED`) and asks
   Gemini for an `InfraSpec`: JSON that must validate against the Pydantic
   model, with one re-ask if it does not. If nothing in the prompt is supported,
   the run ends `REJECTED`.
3. **Generate.** Jinja2 templates render the spec to flat `.tf` files.
4. **Validate.** A sandbox container runs `terraform fmt`, `init`, `validate`
   and Checkov, and returns one JSON result.
5. **Repair.** Each finding is classified by a rule table. A fixable one becomes
   a spec patch that goes through `apply_patches`, then the run goes back to step
   3. That happens at most 3 times, and it stops early on no progress or a
   repeated spec. A patch that would change something you asked for is refused
   and becomes your decision.
6. **Estimate.** Infracost prices the final files. If it fails, the estimate is
   "unavailable", which never fails the run.
7. **Review.** The run rests in `READY`. The run page shows the timeline live
   (Server-Sent Events), the spec with "You asked" and "Assumed" tags, the files,
   the findings and the cost.
8. **Approve.** Every open finding needs a written reason. Then the worker
   commits the files and a generated README to `infra/<project>-<id>/` on a new
   branch and opens the PR.

## Security model

- **The LLM never writes code.** It returns JSON that has to validate against a
  strict schema. Every value is an enum, a bounded number or a name matching
  `^[a-z][a-z0-9-]{1,30}$`, so no value can break out of an HCL string. Resource
  types are fixed by the templates.
- **Sandbox.** It runs one fixed entrypoint with fixed argv lists and no shell.
  It has no network, uses a non-root user, drops all capabilities, sets
  `no-new-privileges`, and has a read-only root filesystem with only sized tmpfs
  mounts writable. Limits: 1 CPU, 256 processes, 1608 MiB of memory and a 120 s
  timeout. Files go in as a tar on stdin, and the result comes out on stdout, so
  no host path is ever mounted. The container gets no environment variables, no
  secrets and no Docker socket.
- **The Docker socket is root-equivalent on the host.** Anyone who can talk to
  it can start a privileged container that mounts `/`. The worker needs it to
  start the sandbox and cost containers, so in compose **only the worker** gets
  it. The API, the web server and every sandbox container never do. The worker
  passes Docker only fixed settings, never text from the user or the LLM. Run the
  worker only on a machine where you would trust that access anyway.
- **Secrets** come only from environment variables, and only the worker gets
  them: the Gemini key, the Infracost key (passed on to the cost container,
  which has network access), and the GitHub token (sent only to
  `api.github.com`). They are `SecretStr` values in the code, so they never
  appear in a repr or a traceback. Neither the API nor the browser ever sees
  them. Use a fine-grained GitHub token limited to one throwaway repository.
- **Approval gate.** Nothing leaves your machine for GitHub until a person
  approves. Every open finding that isn't an accepted baseline needs its own
  written reason, whatever its severity. The reasons are stored with the run
  and listed in the PR description.
- **Prompts go to Google** in real mode. On the free tier they may be used to
  improve Google's products, so never put secrets or confidential details in a
  prompt. The secret check on submit is a narrow safety net, not a scanner.

## What "validated" means (and does not)

The output is **statically validated and policy-checked, not deployed**.
InfraPilot never runs `terraform plan` or `apply`, and it holds no AWS
credentials.

- **What it checks:** HCL syntax, formatting, the AWS provider's schema
  (argument names and types, through `terraform validate` with a pinned
  provider), and Checkov's security policies.
- **What it cannot check:** whether AWS accepts the configuration at apply time.
  That includes invalid combinations of settings, account quotas, name
  collisions (S3 bucket names are global), IAM errors and region availability.
  It also can't check behaviour that only shows up on a real apply or destroy,
  such as the final snapshot name or whether the database username is allowed.
- **The cost estimate** uses Infracost's list prices and leaves out usage-based
  charges (S3 storage, data transfer) unless you supply usage figures.

## Supported infrastructure

- the network (always): a VPC with 2 public and 2 private subnets, and optionally
  one NAT gateway
- up to 2 ECS Fargate services, each behind its own Application Load Balancer
  with CPU autoscaling
- one PostgreSQL RDS database
- up to 3 S3 buckets

`grants` give a service read or read-write access to a bucket. Anything else
(other clouds, caches, queues, Kubernetes, ...) is listed as unsupported. If
nothing in the prompt is supported, the run ends `REJECTED` with the reasons.

## Eval results

`make eval` scores the parser on 12 prompts against the live Gemini API. Every
check is an exact match: outcome, component counts, field values by JSON pointer
and the `explicit` pointers. The prompts never repeat the system prompt's
examples, and the prompt was not tuned toward them. Full method and every run:
[backend/evals/README.md](backend/evals/README.md).

| Run | Model | Score | Stated insecure values the model replaced |
|---|---|---|---|
| 1–3 (2026-12-01) | `gemini-3.5-flash-lite` | 103–105 / 112 (92–94%) | 3 of 6 in each run |
| 4 (2026-12-01) | `gemini-3.6-flash` (now the default) | 112 / 112 (100%), 12 of 12 cases | 0 of 6 |
| 2026-12-06, **partial** | `gemini-3.6-flash` | 91 / 92 over the 10 cases that ran, 9 of 10 fully correct; **2 cases did not run** (rate limits used up the call cap) | 1 of the 2 that ran (encryption off) |

**The 2026-12-06 run is partial.** Rate limits (429) used up the 20-call cap before
two cases got an answer. The eval now reports such cases as NOT RUN and leaves
them out of accuracy, instead of scoring them 0 (see
[backend/evals/README.md](backend/evals/README.md#cases-that-did-not-run)). A full
rerun is pending. Its one real miss: asked to turn encryption off, the model
returned it on. Run 4's 0 of 6 shows the model *can* keep every stated value.
This run shows it doesn't always. Check the parsed spec before you approve.

Real mode also showed the other side of strict validation. On 2026-12-06, one
compose run failed in PARSING because the model wrote a malformed `explicit`
pointer twice in a row, and the retry reached READY. The parser rejects the
output instead of guessing.

## Known limitations

- **The model can quietly replace a value you stated** (encryption off, 0 backup
  days) with a secure default. The "You asked" tag can't catch a value the model
  changed while still listing its pointer, so read the values.
- **The cost container's root filesystem is writable.** It is the one container
  with network access and a secret. The image is distroless, so nothing inside it
  can unpack a tar from stdin. Closing the gap needs a pinned helper binary.
- **Cancel during the sandbox waits for it to finish** (up to about 20 s under
  emulation). The container is not killed straight away.
- **One user.** Every request acts as a seeded demo user, and there is no login.
  The API listens on localhost only.
- **No LLM repair.** A finding with no rule (`llm_fix`) stays open and needs a
  written acceptance. "Re-run with changes" isn't built.
- An internal load balancer accepts traffic from the whole VPC, and each service
  gets its own ECS cluster.
- **Containers share the host kernel.** Docker isn't a strong boundary against a
  kernel exploit. That's fine for single-user local use, but not for a
  multi-tenant service. Rootless Docker or gVisor would be the next step.
- **No general log redaction.** Secrets never reach a log as long as they stay
  `SecretStr`, and Infracost error text has the key redacted, but there is no
  filter that catches token-shaped strings anywhere.
- **Infracost v0.10 sends one usage event per run, and it can't be turned
  off.** It contains resource counts, never file contents or names. Full list:
  [docs/architecture.md](docs/architecture.md#8-cost-container-infracost).
- **The backend image installs dependency ranges from `pyproject.toml`, not a
  lock file**, the same way CI does. Checkov in the sandbox *is* locked with
  hashes.

## Upgrade notes

- **Docker SDK for Python is pinned to `>=7.2,<8`.** The sandbox's stdin/stdout
  transfer depends on the SDK's attach socket (`SocketIO._sock`) and on how it
  closes. Before moving to a new major version, re-run `make test-integration`
  and `make test-acceptance`.
- **`opentelemetry-api<1.46`**: FastAPI 0.165 passes positional arguments that
  1.46 made keyword-only, which breaks every error response. Lift the cap once
  FastAPI is fixed.
- **Infracost stays on the v0.10 CLI with a "CLI v0.1 token".** In our tests the
  v2 CLI accepted only a browser login and downloaded plugins at run time.
  Migrating is possible later.
- **Terraform 1.17.2 and AWS provider 6.74.0** are pinned in `sandbox/Dockerfile`.
  The provider version must match `backend/app/terraform/versions.py`, and a
  unit test checks that. Re-lock Checkov with `make lock-sandbox`.
- **Base images are pinned by digest** (`python:3.12-slim`, `node:26-alpine`,
  `nginx-unprivileged:1.29-alpine`). To update one, run
  `docker buildx imagetools inspect <image>:<tag>`, then paste the new digest.
- **The GitHub REST API version is `2026-03-10`**
  (`backend/app/integrations/github.py`).

## Fresh-clone timing

Measured on 2026-12-06 on an Apple Silicon Mac (Docker Desktop, engine 29.10).
The steps were: clone the repo into an empty folder, run `docker compose up -d`,
then in the browser create a project, submit the replay example and wait for
the run page to show Ready. The build used a new, empty buildx builder, so no
build cache was used and every base image was pulled. `postgres:16` was already
on disk.

| Phase | Time |
|---|---|
| `git clone` | 2 s |
| `docker compose up -d`: 5 images built in parallel (3.9 GB; the amd64 sandbox under emulation is the longest), then migrate, API healthy, web started | 2 min 0 s |
| Browser: page load, create a project, submit | 1 s |
| Run: QUEUED to READY (the sandbox runs under emulation) | 27 s |
| **Total, active time** | **2 min 30 s** (target: under 10 min) |

Wall-clock time from clone to READY was 3 min 21 s, including 47 s of waiting
between the scripted steps. Host ports were moved (`DB_PORT=5433`,
`API_PORT=8002`) because a development stack already held 5432 and 8000. The
folder was named `infrapilot-fresh` so that compose kept it apart from that
stack. The browser part was driven by Playwright's Chromium. In CI (amd64, no
emulation) the `compose` job runs the same flow in about 2.5 minutes, and the
run itself reaches READY in 8 s.

## Repository layout

```
backend/app/api/           HTTP routes, schemas, SSE
backend/app/runs/          state machine, worker loop, steps, approval, cleanup
backend/app/spec/          InfraSpec, LLM parser, patches (the repair guard)
backend/app/terraform/     renderer + Jinja2 templates
backend/app/sandbox/       Docker runner, result parsing
backend/app/findings/      normalisers, rule table, repair planner
backend/app/integrations/  Gemini, GitHub, Infracost, replay recordings
backend/evals/             parser evals (make eval)
sandbox/                   the terraform + checkov image
infracost/                 the cost image
frontend/                  React + Vite + TypeScript run page; Playwright in e2e/
docs/                      blueprint, architecture, ADRs
```
