# InfraPilot

Natural-language requirements to validated, policy-checked Terraform,
delivered as a GitHub pull request after human approval!

Status: starter. See `TASKS.md` for the build order and `CLAUDE.md` for the
rules coding agents must follow. Save the design document as
`docs/blueprint.md`.

## Quick start

```
make install
make test
```

Database (PostgreSQL 16 via docker compose; copy `.env.example` to `.env`):

```
make db        # start PostgreSQL
make migrate   # create the schema
make seed      # create the demo user
make test-db   # schema tests; use a separate infrapilot_test database
```

## Web app (local demo)

Four terminals from the repo root (copy `.env.example` to `.env` first; Node 22.22+ for the frontend):

```
make install && make db && make migrate && make seed   # once
make api                                               # 1: API on http://127.0.0.1:8000
cd backend && .venv/bin/python -m app.runs.worker      # 2: worker (needs Docker + make sandbox, make infracost)
make web                                               # 3: UI on http://localhost:5173
```

Open http://localhost:5173, create a project, click an example prompt and
Submit. The run page shows the live timeline (SSE), the parsed spec with
"You asked" / "Assumed" tags and its assumptions and notes, and the generated files.

- `VITE_API_BASE` sets the API the UI calls (default `http://127.0.0.1:8000/api`);
  put it in `frontend/.env.local` or the environment before `make web`.
  The API's CORS allows only `http://localhost:5173` and `http://127.0.0.1:5173`.
- `make api-types` regenerates `frontend/src/api/schema.d.ts` from the API's
  OpenAPI schema; CI fails if the committed file is stale.
- Frontend checks: `cd frontend && npm run typecheck && npm run lint && npm test && npm run build`.

## Quick demo

Render an example spec and validate it in the offline sandbox (needs Docker;
build the image once with `make sandbox`):

```
cd backend
.venv/bin/python -m app.cli generate tests/fixtures/specs/shop-data.json --out ../out/shop-data
```

Real output:

```
Rendered 6 files: versions.tf, providers.tf, network.tf, database.tf, storage.tf, outputs.tf
Running sandbox (timeout 120s)...
  fmt       pass                0.1s
  init      pass                1.1s
  validate  pass                6.4s
  checkov   done                5.4s
Checkov: 37 passed, 13 failed
warning: 13 Checkov check(s) failed; they do not fail the run yet
Output: /home/lenovo/infrapilot/out/shop-data
```

`--out` must be a new or empty directory; the CLI never overwrites or
deletes anything. The folder gets the `.tf` files and `result.json`, the
sandbox's raw result (every step's exit code, duration and output).
Output files are kept on every exit code except when the spec is invalid or
unsupported, or `--out` is refused; on 1 and 3 they are kept for inspection.
`out/` is git-ignored.

| Exit code | Meaning |
|---|---|
| 0 | fmt, init and validate passed and the Checkov scan completed (failed checks are a warning) |
| 1 | fmt, init or validate failed |
| 2 | bad input: invalid spec, unsupported component, `--out` not new/empty |
| 3 | sandbox problem: SandboxError, Docker unavailable, timeout, out of memory, out of writable space, or the Checkov scan did not complete |
| 130 | interrupted with Ctrl+C |

### Sandbox isolation

Every sandbox container (`app/sandbox/runner.py`, `CONTAINER_KWARGS`) runs the
image's fixed entrypoint with: no network, user 10001, all capabilities dropped,
`no-new-privileges`, 1 CPU, 256 pids, a 120 s timeout, no environment from the
host, no mounts from the host, labels `infrapilot.sandbox=1` and
`infrapilot.run_id`, and it is always removed.

- **Read-only root filesystem.** The only writable places are tmpfs mounts
  (in-memory filesystems) with explicit sizes, all `noexec,nosuid,nodev`:
  `/work` 32 MiB, `/tmp` 32 MiB, `/dev/shm` 8 MiB. Measured on the largest
  fixture: `/work` holds ~30 KB (inputs, the `.terraform` symlink tree, the lock
  file), `/tmp` ~250 KB (Checkov's grammar cache), `/dev/shm` nothing. HOME is
  not writable and nothing needs it. A full area stops the run with
  `sandbox_disk_full` ("the sandbox ran out of writable space"), not a crash.
- **Largest file**: 16 MiB (`RLIMIT_FSIZE`), below the tmpfs sizes, so one
  runaway file stops with EFBIG before it fills an area.
- **Transfer.** Docker's archive API cannot write into a read-only container
  (it refuses with "container rootfs is marked read-only", even into a tmpfs)
  and cannot see tmpfs contents. So the `.tf` files go in as a tar on the
  container's stdin and the result comes back as JSON on its stdout, with logs
  on stderr, over one Docker attach socket. No host path is involved.
- **Memory: 1608 MiB** = a 1.5 GiB process budget + every tmpfs at full size.
  The lowest limit at which a full run passes (`terraform validate` is the
  peak): 512 MiB on amd64 (Task 3) and 768 MiB under Rosetta emulation on
  Apple Silicon (OOM-killed at 704 MiB). 1.5 GiB is 2x the emulated floor.
  tmpfs pages are charged to the container's memory limit and cannot be
  reclaimed (there is no swap): 400 MiB written into a tmpfs under a 256 MiB
  limit got the container OOM-killed. So the limit must cover every tmpfs
  size, or filling one would be an OOM kill instead of a clean "disk full".

**Orphaned containers.** A container whose worker was killed stays behind. The
worker removes them on start and every 5 minutes (`--cleanup-every`,
`app/runs/cleanup.py`), only when the database says nobody can be using them:
the run is READY or terminal, or active with a heartbeat older than the stale
threshold (its worker is dead), or not in this database and the container is
older than 1 hour (`--orphan-max-age`). Containers without a `run_id` label
(the CLI's) are never touched. If Docker is down, the worker logs a warning and
carries on.

## From a prompt (LLM parser)

The worker's PARSING step turns the prompt into an `InfraSpec` with Gemini
(`gemini-3.6-flash` by default, set with `LLM_MODEL`). Put a free key from
Google AI Studio in `.env` as `LLM_API_KEY`. With `LLM_PROVIDER=gemini` and no
key, the worker refuses to start. `LLM_PROVIDER=fake` needs no key and parses
every prompt to a fixed demo spec; `LLM_FAKE_SPEC=<path to a spec JSON>` (fake only)
replaces it, e.g. `tests/fixtures/demo/repair-demo.json` to show a repair and a user
decision. The `parsed` event names the model that answered (`fake` for the fake
provider, with `(fallback)` when the fallback answered). A whole parse gets one time budget (`LLM_DEADLINE_S`,
default 60 s), and `LLM_FALLBACK_MODEL` (optional) is tried once if the main
model keeps failing.

```
make db migrate seed
cd backend && .venv/bin/python -m app.runs.worker &
.venv/bin/python -m app.runs.enqueue --prompt "a private bucket called release-artifacts and a Postgres database"
```

- Supported today: up to 2 ECS Fargate services (each behind its own
  Application Load Balancer, with CPU autoscaling), one PostgreSQL database and
  up to 3 S3 buckets, plus the network. A service needs the NAT gateway, and
  `grants` give it read or read-write access to a bucket. The container image
  and an optional ACM certificate are Terraform variables you set at apply
  time: without a certificate the load balancer serves HTTP only; with one it
  adds HTTPS and port 80 redirects to it. Tasks may send only HTTPS (443) out,
  plus PostgreSQL to their own database; an app that calls other ports needs
  its own egress rule. For a public service in `prod`, a missing WAF and
  missing load balancer access logs are shown as decisions for you, not as
  accepted defaults.
- Known limits of the service template: an internal load balancer accepts
  traffic from the whole VPC (the spec has no "who calls whom"), and each
  service gets its own ECS cluster.
- Anything else (other clouds, caches, queues, Kubernetes, ...) is listed as
  unsupported. If nothing in the prompt is supported, the run ends REJECTED
  with the reasons.
- `make eval` scores the parser on 12 prompts with the real API (results in
  `backend/evals/README.md`). `make test-llm` runs one live test. Neither
  runs in CI, and `make test` needs no key.

**Privacy:** on the free Gemini tier, Google may use requests to improve its
products. Prompts are sent to Google as written, so never put secrets,
credentials or confidential details in a prompt. As a safety net, the API and `enqueue` refuse a prompt
that contains an obvious secret (an AWS access key ID, a private key block, a
GitHub token, or `password=`/`secret:` followed by a value), with 422
`possible_secret`. The worker checks again before calling the LLM, and ends
such a run REJECTED (`possible_secret`). The check is deliberately narrow: it
is not a scanner.

**Known limitation: the model can replace a value you stated with a secure
default.** If you ask for encryption off, versioning off or 0 days of backups,
the LLM may silently write the default instead. Measured on the eval's 6
stated insecure values per run:
- `gemini-3.5-flash-lite` replaced 3 of 6 in each of 3 runs (50%).
- `gemini-3.6-flash`, now the default, replaced 0 of 6 in its one run.

One run doesn't prove the rate is zero, so check the parsed spec before
approving. The run page's Spec tab tags every field "You asked" (its JSON
pointer, or a parent's, is in the model's `explicit` list) or "Assumed". A
stated value the model dropped from `explicit` shows up as Assumed. The tag
cannot catch a value the model changed while still listing its pointer, so
read the values, not only the tags. "Re-run with changes" (a corrected child
run, blueprint sections 11 and 8) is not built yet.
Details are in `backend/evals/README.md`.

**`encryption: false` does not make an unencrypted bucket.** Since January
2023, S3 encrypts every new object with S3-managed keys (SSE-S3), and that
cannot be switched off. `encryption: false` only leaves out the explicit
`aws_s3_bucket_server_side_encryption_configuration` resource. The parser
adds this to the spec's assumptions whenever a bucket has `encryption: false`
("S3 encrypts all new objects by default (SSE-S3); this only omits the
explicit configuration."), and the Spec tab shows it under "Assumptions and
notes". For the same reason Checkov's CKV_AWS_19 never fails on these
templates, so no repair turns encryption on.

**Automatic repair rules are tested against real Checkov.** The repair loop
fixes seven checks (versioning off, four public-access checks, backups off,
deletion protection off). `make test-integration` renders, for each one, a
spec with the problem present and asserts that the sandbox's Checkov reports
it, and that it stops reporting it once the field is fixed
(`tests/integration/test_rule_liveness_docker.py`). Five former rules could
never fire on these templates and are retired, each with its reason, in
`RETIRED` in `backend/app/findings/rules.py`. The same test fails if one of
them starts firing again.

## Cost estimate (Infracost)

ESTIMATING prices the final attempt's files with the Infracost CLI and the
run page's Cost tab shows the monthly total and a per-resource table, labelled
"Infracost estimate, list prices, excludes usage-based charges".

**Uses the v0.10 CLI with a CLI v0.1 token; the v2 CLI's non-interactive auth
is a possible future migration.** Put the dashboard's "CLI v0.1 token" in
`.env` as `INFRACOST_API_KEY` and build the image once with `make infracost`.
(The v2 CLI accepted only a browser login in our tests and downloads plugins
at runtime.)

- **Image** (`infracost/Dockerfile`, `infrapilot-infracost:dev`): the
  v0.10.54 release binary, checked against a pinned SHA-256 and the release's
  `.sha256`, on distroless static (no shell), user `nonroot`. The release ships
  linux amd64 and arm64 binaries, so the image builds natively on both (no
  emulation on Apple Silicon, unlike the sandbox).
- **Container**: outbound network (it calls `pricing.api.infracost.io`),
  1 CPU, 256 MiB, 128 pids, no capabilities, 60 s timeout, always removed,
  labelled `infrapilot.infracost=1` and `infrapilot.run_id`. Its only
  environment variable from the worker is `INFRACOST_API_KEY`: no AWS, LLM or
  GitHub keys. Files go in and the JSON report comes out through the Docker
  archive API. **Security-boundary gap: its root filesystem is writable.**
  This is the one container with outbound network access and a secret (the
  Infracost key), and it is not read-only: a compromised CLI could write
  anywhere in its filesystem (one file is capped at 10 MB, total disk use is
  not). Why it is deferred: the sandbox's read-only root needs something in the
  container to unpack the tar from stdin into a tmpfs; this image is
  distroless, with no shell or Python, only the `infracost` binary as the
  entrypoint, and the archive API cannot write into a read-only container.
  Closing it means adding a pinned helper binary to the image. It runs no
  provider plugins, only the pinned, hash-checked CLI. The key is never logged or stored, but it is in the
  container's configuration, so anyone who can run `docker inspect` on the
  host can read it. **Run the worker only on a host where Docker access is
  trusted** (it is root-equivalent anyway, blueprint section 7).
- **Data sent**: price queries (`POST /graphql`: resource types and the
  attributes that set a price, such as region, instance class and storage size),
  plus one usage event per run, described below. Update checks, Infracost Cloud
  upload and `.env` loading are off (`INFRACOST_SKIP_UPDATE_CHECK`,
  `INFRACOST_ENABLE_CLOUD=false`, `INFRACOST_DISABLE_ENVFILE`). A debug-level
  run contacted only `pricing.api.infracost.io` (two `/graphql` calls, one `/event`).
- **The usage event cannot be disabled in v0.10.54.** After every run the CLI
  sends `POST https://pricing.api.infracost.io/event` with
  `{"event": "infracost-run", "env": {...}}` and the usual headers (`X-Api-Key`,
  a `User-Agent` with the CLI version, a random per-process trace id). The only
  off switch is the CLI's internal test mode (`INFRACOST_ENV=test`), which also
  changes other behaviour, so we do not use it. From the v0.10.54 source
  (`cmd/infracost/run.go` `buildRunEnv`, `internal/config/run_context.go`,
  `internal/apiclient/pricing.go` `AddEvent`), `env` holds:
  - CLI and platform: `version`, `fullVersion`, `os`, `isTest`, `isDev`,
    `ciPlatform`, `ciScript`, `cliPlatform` and CI threshold settings (empty here);
  - the command: `command`, `flags` (flag names only), `outputFormat`,
    `dashboardEnabled`, `cloudEnabled`, `isDefaultPricingAPIEndpoint`, `parallelism`;
  - the run: `runId`, `runSeconds`, `currency`, `projectCount`, `projectTypes`,
    `project_type`, `tfProjectRunTimeMs`, `usingCache`, `cacheErrors`;
  - counts by resource type: `supportedResourceCounts`, `unsupportedResourceCounts`,
    `noPriceResourceCounts`, totals, estimated/unestimated usage counts, and
    `pricesNotFoundList` (`resource_type.component` keys without a price) when
    there are any;
  - `installId`: a random UUID kept in the CLI's state file. Each cost container
    starts empty, so every run sends a new one.

  It does not contain file contents, resource names, tags, the spec or the
  prompt. It is tied to your account by the API key header, like every call.
- **Never blocks a run.** No key, a timeout, a CLI error or a missing image
  records "Cost unavailable" with the reason, and the run still reaches READY.
- **Cache**: an estimate is reused for 24 hours by any run whose files are
  byte-identical and priced by the same CLI version.
- Variables without defaults (container image) stay unset: v0.10 ignores
  them and no price depends on them.

## Upgrade notes

- **Docker SDK (`docker` for Python) is pinned to `>=7.2,<8`** (tested with
  7.2.0). The sandbox's stdin/stdout transfer relies on how the SDK exposes
  the attach socket (`SocketIO._sock`) and on its close behaviour (the HTTP
  response must be closed before the socket). Before allowing a new major
  version, re-run `make test-integration` and `make test-acceptance`.

## What this does not do

It never runs `terraform plan` or `apply` and holds no AWS credentials.
Output is statically validated, not proven deployable.
Behaviour that only a real apply shows is not verified, for example the
final snapshot name used on destroy, or whether AWS accepts the database
username and storage settings.
