# InfraPilot: rules for coding agents

InfraPilot turns a natural-language request into validated, policy-checked
Terraform and opens a GitHub PR after human approval. The full design is in
`docs/blueprint.md`. Read the section relevant to your task before coding.
Work through `TASKS.md` in order, one task per session.

## Invariants (never break these; ask the user before changing any)

1. The LLM returns only JSON that validates against a Pydantic model.
   It never returns HCL, shell commands, or file paths.
2. Terraform is produced only by Jinja2 templates in
   `backend/app/terraform/templates/`. No string-built HCL elsewhere.
3. Repairs change the spec, never the `.tf` files. All patches go through
   `app.spec.patches.apply_patches`, which enforces the tunable list and the
   lock on user-explicit fields. Do not bypass or loosen it.
4. Status changes go through `app.runs.states.assert_transition`.
5. Sandbox commands are the fixed argv lists in `sandbox/runner.py`.
   Never `shell=True`. Never build a command from user or LLM text.
6. Sandbox containers get: no network, no bind mounts or volumes, no host
   paths, no Docker socket, no secrets. Their root filesystem is read-only;
   the only writable places are size-limited tmpfs mounts. Files go in as a
   tar on the container's stdin and the result comes out on its stdout, over
   the Docker attach stream: in memory, never through a host path. (The cost
   container, which has network and one secret, still uses the Docker archive
   API: see Task 18 notes.)
7. The API process does no slow or external work. The worker does.
8. No `terraform plan` or `apply`. No AWS credentials anywhere.
9. Secrets come from environment variables only. Never log or return them.
10. Do not add Redis, Celery, LangGraph, LocalStack, or a second database.

## Working rules

- Verify before you use: check a library's real API (installed version or
  docs) instead of guessing. If you cannot verify, say so.
- Smallest change that completes the task. No speculative abstractions.
- Every task ends with tests that pass. Run them; paste the result.
- A test that cannot fail is not a test. Include a failing-input case.
- If a task's acceptance check cannot be met, stop and report why.
  Do not weaken the check or stub the behaviour.
- Do not edit files under `backend/app/spec/`, `backend/app/runs/states.py`
  or `backend/app/findings/models.py` without stating the reason first:
  they are shared contracts.
- Explain each non-obvious decision in one or two sentences in the PR or
  session summary. The developer must be able to defend the code.

## Layout

```
backend/app/api/           HTTP routes, schemas, SSE
backend/app/core/          settings, DB session, logging
backend/app/models/        SQLAlchemy models
backend/app/runs/          state machine, worker loop, events
backend/app/spec/          InfraSpec, LLM parser, patches
backend/app/terraform/     renderer + templates
backend/app/sandbox/       Docker runner, result parsing
backend/app/findings/      normalisers, rule table, repair planner
backend/app/integrations/  llm.py, github.py, infracost.py
backend/tests/             unit/, integration/, fixtures/
sandbox/                   image for terraform/checkov
frontend/                  React + Vite + TS run page (Task 10)
```

## Commands

```
make install     install backend deps into a virtualenv
make test        unit tests (no Docker, no network)
make lint        ruff
make db          start PostgreSQL
make migrate     alembic upgrade head (DATABASE_URL)
make seed        create the demo user (idempotent)
make test-db     PostgreSQL tests (marker: db; needs make db)
make api         HTTP API on 127.0.0.1:8000 (needs make db, migrate, seed)
make web         frontend dev server on localhost:5173 (VITE_API_BASE)
make api-types   regenerate frontend/src/api/schema.d.ts (CI checks it)
make sandbox     build the sandbox image
make infracost   build the cost image (native arch; Infracost v0.10 CLI)
make test-integration  build the image, run Docker tests (marker: docker)
make test-acceptance   worker crash/recovery and cost tests (markers: docker and db; needs make db)
make lock-sandbox      re-lock checkov deps with hashes (sandbox/requirements.txt)
make test-llm    one live Gemini test (marker: llm; needs LLM_API_KEY; not in CI)
make test-github one live PR in the sandbox repo (marker: github; needs GITHUB_TOKEN and
                 INFRAPILOT_GITHUB_TEST_REPO; not in CI)
make eval        parser evals with the real API (backend/evals; not in CI)
docker compose up  the whole demo on localhost:8080 (replay mode; real mode: REPLAY_MODE=0
                 and keys in .env); only the worker gets the Docker socket
make demo-smoke  checks a running compose demo: a replay run reaches READY (CI job compose)
make test-e2e    Playwright (frontend/e2e): replay worker, real API, sandbox, PostgreSQL;
                 database <db>_e2e, API 8001, web 5174 (built app, vite preview); fails if
                 those ports are taken (needs make db and the sandbox image)
```

## Stack (fixed)

Python 3.11+, FastAPI, Pydantic v2, SQLAlchemy 2, Alembic, PostgreSQL 16,
Jinja2, Docker SDK for Python, httpx, pytest. Frontend: React, Vite,
TypeScript, Tailwind, TanStack Query.

## Status of this starter

Tested: `app/spec`, `app/runs/states.py`, `app/findings/models.py`,
`app/terraform` (golden tests, including the database template),
`app/sandbox` and `sandbox/` (unit tests, plus Docker integration tests via
`make test-integration`, not run in CI).
Sandbox (Task 18): read-only root; tmpfs `/work` 32 MiB, `/tmp` 32 MiB, `/dev/shm` 8 MiB;
files 16 MiB max; memory 1608 MiB = 1.5 GiB process budget + every tmpfs (tmpfs counts
toward the limit); tar in on stdin, JSON result out on stdout (`StreamPump`). A full area
gives `disk_full` and the run fails `sandbox_disk_full`. Known gap: the Infracost container
keeps a writable root (distroless, nothing inside can unpack stdin).
API (`make api`, `app/api/`): projects, submit (Idempotency-Key), run status,
files, findings, cancel, SSE events (`event: end` closes the stream at READY or a
terminal state). Demo user only; 503 `demo_user_missing` until `make seed`.
Approve (`POST /runs/{id}/approve`, `app/runs/approval.py`): every open finding on the
latest attempt that is not `accepted_baseline` needs one acceptance with a non-blank
reason (409 `approval_incomplete` naming missing/blank/duplicate/unmatched; 409
`not_ready`; 409 `run_active` with `active_run_id`, nothing written). Row locked;
READY -> PUBLISHING, `status` and `approved` events and `runs.accepted_findings`
(migration 0002) in one transaction. `app/runs/pr_description.py` builds the PR body
(user text in code spans; kept under 60,000 characters). Approve is 409
`no_github_repo` when the project has no repository (nothing written).
PUBLISHING (`steps.publishing`, `app/integrations/github.py`, httpx, REST API
2026-03-10) puts the final attempt's files plus a generated `README.md`
(`app/runs/readme.py`, `app/runs/templates/README.md.j2`) in ONE commit on
`infrapilot/run-<12 hex>` in `infra/<project slug>-<project id>/`, based on the
repo's default branch, then opens or reuses the PR: PUBLISHED with `pr_url`,
`pr_number`, `branch` and a `published` event; any failure goes back to READY with
the error and a `publish_failed` event. Reruns reuse the branch, skip the commit when
the tree is unchanged, and reuse the open PR. Reruns build on the branch head (commits
others pushed there are kept); a 422 on the ref update (branch moved) re-reads and
rebuilds once, then READY `branch_changed`. Only generated file names are ever
deleted from the folder. 401/403/404/invalid repo: no retry; 5xx, network errors and
rate limits: 3 retries within 60 s. `Worker(publish=...)` is required; no
`GITHUB_TOKEN`: one startup warning, publishes return "GitHub token not configured".
`GET /runs/{id}/pr` returns `{url, number, branch}` or 404. `make test-github` opens a
real PR (marker `github`; only `adityaj1706/infrapilot-sandbox-repo`), then closes it and
deletes its branch unless `KEEP_GITHUB_TEST_PR=1`. A system error
or the recovery cap in PUBLISHING returns to READY (`worker.failure_target`). Every new run starts with a
`created` event (API submit and enqueue, same transaction).
Web (`make web`, `frontend/`): home (projects with an optional repository, prompt,
examples) and run page (reason box per blocker and a "Create pull request" footer,
`src/lib/approval.ts`; the PR link when PUBLISHED and the publish error in plain words
after a bounce, `src/lib/publish.ts`;
timeline via SSE with readable repair entries, Spec tab with Changed by repair/You
asked/Assumed tags, Files tab with Shiki, Findings tab; attempt selector on both).
Vitest for pure logic in `src/lib/`; no Playwright yet. Types come from OpenAPI.
Worker (`python -m app.runs.worker`, `python -m app.runs.enqueue --prompt`):
PARSING calls the LLM (`app/spec/parser.py`, `app/integrations/llm.py`; Gemini,
or `LLM_PROVIDER=fake` for the fixed `DEMO_SPEC`); unsupported-only prompts end
REJECTED. Services render `service_<name>.tf` (ECS Fargate, ALB, autoscaling, task
role with least-privilege grants; task egress is TCP 443 plus 5432 to its database)
and `variables.tf` (image, optional certificate). `rules.classify_for_spec` makes
WAF and ALB access logs `needs_user` for a public service in `prod`.
VALIDATING stores classified findings on the attempt (`app/findings/normalise.py`,
`rules.py`: every check firing on the templates has a rule; an unknown check is
`llm_fix`; an unreadable report fails the run). Any `auto_fix` finding goes to
REPAIRING (`app/findings/repair.py`), the one place that applies the user lock
(locked -> `needs_user`) and decides to stop: `repair_stopped` event with
`cap` (3 attempts), `no_progress`, `no_patch` or `cycle`. Each applied or
locked patch writes a `repair` event. No LLM repair (`llm_fix` stays open).
Every `auto_fix` rule is proven live by `tests/integration/test_rule_liveness_docker.py`
(fires on its problem spec, cleared by its fix); checks that cannot fire on the
templates are in `rules.RETIRED` with a reason. The parser appends an SSE-S3 note to
`assumptions` for any bucket with `encryption: false` (`add_notes`).
Each finding records its `reason` and `decision` when classified, locked or stopped;
`GET /runs/{id}/findings?attempt=N` adds `validated` (scan completed), `fixed` (linked to an
applied patch) and `no_longer_reported` (`app/findings/report.py`).
The `parsed` event names the model (`fake` for the fake provider; `LLM_FAKE_SPEC`).
ESTIMATING runs the Infracost v0.10 CLI (`app/integrations/infracost.py`, image
`infracost/`, `make infracost`) on the final attempt's files with `INFRACOST_API_KEY`;
the cost container has egress and that one secret. No key, timeout, CLI error or
Docker error records `cost` as `{source: "unavailable", reason, message}` and the run
still reaches READY; a `cost` event either way. Estimates are reused for 24 h by
byte-identical files (`files_hash`) and the same CLI version. Cost tab on the run page.
Sandbox containers carry `infrapilot.sandbox=1` and `infrapilot.run_id` labels
(cost containers `infrapilot.infracost=1` and `infrapilot.run_id`). The worker sweeps on
start and every 5 min (`app/runs/cleanup.py`, pure `removal_reason`): removes a labelled
container when its run is READY/terminal, active with a stale heartbeat, or unknown to this
database and older than 1 h; never one without a `run_id` label. Docker down: a warning.
Retry (Task 19): a FAILED run's Retry button submits the same prompt with `parent_run_id`
(same project, else 422 `invalid_parent_run`; part of the idempotency comparison); the run
page links to its parent. Replay mode (`REPLAY_MODE=1`, worker; `app/integrations/replay.py`,
recordings in `app/integrations/recorded/`): recorded Gemini spec through the real parser,
recorded Infracost report (version tagged `+replay`, so never a cost-cache hit for a real run),
fake publisher (`https://replay.invalid/...`); a `replay` event at QUEUED -> PARSING,
`RunOut.replay`, a banner and timeline entry. Refuses to start with `GITHUB_TOKEN` set.
`DELETE /projects/{id}`: locks the project, then its runs; 409 `project_busy` with
`active_run_ids` while any run is active; else 204 and ON DELETE CASCADE. A submit that loses
the race gets 404 (foreign key), never a 500 or an orphan. Delete dialog on the home page
(type the name); a deleted run's page says "This run no longer exists". CORS origins:
`CORS_ORIGINS` (`ApiSettings`; methods GET, POST, DELETE). Playwright: `frontend/e2e/`
(replay flow and delete against the real stack; failure states with route mocks). CI job
`docker`: images, `make test-integration`, `make test-acceptance`, `make test-e2e`.
Compose demo (Task 20): `docker compose up` builds the backend, web, sandbox (amd64) and
Infracost images and runs db, migrate, api, worker and web (nginx, 8080). Replay mode by
default; the Docker socket and keys go to the worker only. Docs: `README.md`,
`docs/architecture.md`, `docs/adr/` (one file per fixed decision).
