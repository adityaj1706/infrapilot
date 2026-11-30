# Tasks

One task per agent session. Start each session with:
"Read CLAUDE.md and the named blueprint section. Do Task N only. Show me
your plan before writing code."

Do not start a task until the previous one's acceptance check passes.

## Week 1: deterministic core (no LLM, no UI)

### Task 1: Baseline
Blueprint: section 10.
- Run `make install` and `make test`. All starter tests must pass.
- Add a GitHub Actions workflow running `make lint` and `make test`.
Accept: CI is green on the first push.

### Task 2: Templates for network and bucket
Blueprint: section 6.
- Create `app/terraform/renderer.py`: `render(spec: InfraSpec) -> dict[str, str]`
  mapping file name to content. File names come from a fixed set.
- Templates: `versions.tf`, `providers.tf`, `network.tf`, `storage.tf`,
  `outputs.tf`. Bucket template must honour `encryption`, `versioning`,
  `public_read`.
- Golden-file tests for 2 example specs in `tests/fixtures/specs/`.
Accept: rendering is deterministic (same spec, byte-identical output) and
golden tests pass.

### Task 3: Sandbox image and runner
Blueprint: section 7.
- Verify and pin current Terraform, AWS provider, Checkov versions in
  `sandbox/Dockerfile`. Build it.
- Prove `terraform init -backend=false` works with `--network none`.
- Create `app/sandbox/runner.py`: create container, copy files in through
  the archive API, start, wait with timeout, copy `result.json` out, remove.
- Record the memory `terraform validate` needs; set the limit accordingly.
Accept (integration tests, need Docker):
  1. Task 2 output passes `init` and `validate` with no network.
  2. A broken `.tf` file yields a structured failure, not a crash.
  3. A network call inside the container fails.
  4. A run exceeding the timeout is killed and reported.

### Task 4: Database template
Blueprint: section 6.
- `database.tf`: RDS PostgreSQL, subnet group, security group,
  `manage_master_user_password = true`.
- Golden test plus a sandbox validation test.
Accept: a spec with network + bucket + database validates in the sandbox.

### Task 5: CLI
- `python -m app.cli generate path/to/spec.json --out dir/` renders, runs the
  sandbox, prints a summary, exits non-zero on failure.
Accept: one command takes an example spec to validated files.
This is the week-1 demo.

## Week 2: first end-to-end run
Blueprint: sections 4, 5, 8, 9.

### Task 6: Models and migrations
Six tables from section 8, with the indexes listed there.

### Task 7: Worker and state machine (no repair yet)
Claim with `FOR UPDATE SKIP LOCKED`, heartbeat, recovery of stale runs.
States: PARSING (stub returning a fixed spec), GENERATING, VALIDATING,
READY. Every transition writes a `run_events` row in the same transaction.
Accept: kill the worker mid-run, restart, run finishes exactly once.

### Task 8: API and SSE
Submit, status, files, events. Idempotency key. 409 on an active run.
Approve is deferred to the publish task (no worker handles PUBLISHING yet).

### Task 9: LLM parser
`LLMClient` interface, one real provider, one fake. One re-ask on invalid
JSON. Unsupported requests end REJECTED.
Accept: parser tests pass using the fake; 5 example prompts produce the
expected specs with the real provider.

### Task 10: Minimal run page
Prompt box, live timeline, spec view, file viewer.
Accept: the example prompt in the browser reaches READY. Week-2 demo.

## Weeks 3 to 5
Write these tasks at the end of week 2 from blueprint section 13, in the
same format: scope, files, acceptance check.

Carry-over from Task 8, for the publish (approve) task: `POST /runs/{id}/approve`
must return 409 when another run in the project is active. READY is not in
ACTIVE, so a new run can start while one waits for approval, and
READY -> PUBLISHING then violates `uq_runs_one_active_per_project`: catch that
violation and answer 409 with the active run's id, as submit does.

Carry-over from Task 4, for the generated-README task: the generated
`README.md` must explain the database final snapshot (always taken, named
`<identifier>-final-<creation time>`, kept by AWS and billed until deleted),
how to delete an old final snapshot before destroying a recreated database
again, and that `deletion_protection` must be applied as `false` before
`terraform destroy`.
