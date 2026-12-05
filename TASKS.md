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

## Week 3: findings and repair
Blueprint: sections 5, 6, 14.

### Task 11: Finding normalisers and the findings endpoint
- `app/findings/normalise.py`: Checkov JSON and `terraform validate -json`
  / `fmt` results to `Finding`. (The sandbox already runs Checkov with
  `--output json`; its argv does not change.)
- `app/findings/rules.py`: the classification table (check_id to class and
  severity, since offline Checkov reports none), with a reason per entry;
  the `accepted_baseline` reasons are the documented baseline.
- VALIDATING stores the findings on the attempt (`run_attempts.findings`).
  A template error (`validate`/`fmt` failure) stays `internal`: FAILED.
- `GET /runs/{id}/findings` with optional `?attempt=`, owner-scoped (404).
- Fixtures: recorded Checkov and `validate` output in `tests/fixtures/`.
Accept: recorded tool output maps to the expected findings (including an
unknown check and a malformed report); a run's attempt in the database holds
classified findings; the endpoint returns them and 404s for another user.

### Task 12: Repair loop (rule table, lock, cap, progress)
- `app/findings/repair.py`: `auto_fix` rules map a finding to spec patches.
  All patches go through `apply_patches` (unchanged). A patch on an explicit
  path is refused and the finding becomes `needs_user`.
- REPAIRING state in the worker: VALIDATING -> REPAIRING when fixable
  findings remain and attempts < 3; REPAIRING -> GENERATING when a patch is
  accepted; -> ESTIMATING on no progress (spec hash seen before, or fixable
  count did not drop, using `made_progress`). Each attempt stores its spec,
  patches and findings. Each patch writes a `repair` event.
- No LLM repair (`llm_fix` stays open; P1).
Accept: a spec with insecure defaults is repaired in the timeline; a locked
field becomes a user decision; a repeated spec hash stops the loop; the loop
stops at three attempts and the run still reaches READY with open findings.
Tests for each, plus an illegal-transition case.

### Task 13: Service template
Blueprint: section 6. Cut first if behind (section 13).
- `service_<name>.tf` (ECS Fargate, ALB, security groups, target-tracking
  autoscaling, log group, task role), `variables.tf` (container image,
  optional certificate ARN), `grants` as least-privilege IAM on the task role.
  The database security group admits only the service security group.
- Remove the GENERATING failure for specs with services.
- Golden tests for 2 specs; one sandbox validation test.
Accept: network + service + database + bucket validates in the sandbox; its
Checkov findings are classified and the repair loop runs on them.

### Task 14: Findings tab and repair timeline
Blueprint: section 11.
- Timeline: one entry per repair attempt with finding, patch
  (`encryption: false -> true`) and whether a rule made it.
- Spec tab: "Changed by repair" tag. Findings tab: Fixed, Needs your
  decision, Accepted baseline. Attempt selector on the Files tab.
- Regenerate API types (`make api-types`). Vitest for the grouping logic.
Accept: the Task 12 demo spec shows its repairs and open decisions in the
browser. Week-3 demo.

## Week 4: review and publish
Blueprint: sections 4, 7, 9, 11.

### Task 15: Infracost estimate
- A second, tiny image with egress allowed and only the Infracost key
  (`INFRACOST_API_KEY` from the worker env: the dashboard's "CLI v0.1 token"
  for the v0.10 CLI). No files from the user's machine, no other secrets.
- ESTIMATING runs it on the final files; on any failure records cost as
  unavailable and continues (never blocks). Cache results per hash of the
  rendered files and CLI version (not the spec hash: a template change gives
  the same spec different files), for 24 h.
- `app/integrations/infracost.py`; Cost tab with the label "Infracost
  estimate, list prices, excludes usage-based charges" or "Cost unavailable".
Accept: with a key, a run shows a real monthly cost; without one, "Cost
unavailable" and the run still reaches READY. Tests with recorded Infracost
JSON (success, error, timeout).

### Task 16: Approve endpoint and review flow
- `POST /runs/{id}/approve` with `{accepted_findings: [{check_id, resource,
  reason}]}`: 409 unless READY; READY -> PUBLISHING via `assert_transition`,
  with an event, in one transaction.
- Approval gate (decided in Task 14): before approval, every open finding
  that is not `accepted_baseline` (`needs_user`, still-open `auto_fix`, and
  unclassified `llm_fix`) must be explicitly accepted with a written reason,
  whatever its severity; otherwise 409. Accepted findings and reasons go into
  the PR description. The Findings tab already shows these as "Needs your
  decision" and "Unclassified" (the latter keeps its own group but counts).
- Carry-over from Task 8: approve must return 409 when another run in the
  project is active. READY is not in ACTIVE, so a new run can start while one
  waits for approval, and READY -> PUBLISHING then violates
  `uq_runs_one_active_per_project`: catch that violation and answer 409 with
  the active run's id, as submit does.
- Footer bar: "Create pull request", enabled only in READY with no
  unaccepted blockers; reasons entered per blocker.
Accept: API tests for not-READY, unaccepted blocker (a low-severity
`needs_user`, an open `auto_fix` and an `llm_fix` each block), accepted
blocker, a blank reason (409), another active run (409, nothing written),
and success with the reasons in the PR description.
Until Task 17, PUBLISHING runs a PLACEHOLDER (`steps.publishing`) that returns
the run to READY with "Publishing to GitHub isn't available yet"; Task 17
replaces it and uses `app/runs/pr_description.build_pr_description`.

### Task 17: GitHub publisher and generated README
- `app/integrations/github.py`: Git Data API (blobs, tree, commit, ref) so
  all files land in one commit; branch `infrapilot/run-<short id>`; an
  existing branch or PR is reused. Token from the worker env only; never sent
  to the LLM, the sandbox or the browser.
- PUBLISHING -> PUBLISHED, or back to READY with the error shown.
  `GET /runs/{id}/pr` returns `{url, number, branch}` or 404. PR link in UI.
- Generated `README.md` (template): summary, assumptions, unsupported asks,
  accepted findings with reasons, cost.
- Carry-over from Task 4: the generated `README.md` must explain the
  database final snapshot (always taken, named
  `<identifier>-final-<creation time>`, kept by AWS and billed until deleted),
  how to delete an old final snapshot before destroying a recreated database
  again, and that `deletion_protection` must be applied as `false` before
  `terraform destroy`.
Accept: approving a run opens a real PR in a test repository with summary
and cost. Mocked-HTTP tests: success, 401, 422 branch exists, PR exists.
Week-4 demo.

## Week 5: hardening and proof
Blueprint: sections 7, 11, 14, 16.

### Task 18: Sandbox hardening and container cleanup
- Close the known gap: read-only root filesystem with a size-limited
  writable work area.
- Remove orphaned sandbox containers, only for runs that are finished or
  stale in the database (labels `infrapilot.sandbox`, `infrapilot.run_id`).
Accept: Docker tests: a write outside the work area fails; a run that
fills the work area fails cleanly; timeout and no-network tests still pass;
cleanup removes a finished run's container and keeps an active run's.

### Task 19: Failure states, replay mode and an end-to-end test
- Retry button on FAILED: creates a new run with the same prompt. The
  REJECTED, FAILED and CANCELED panels and the "Reconnecting" hint after 3 s
  already exist (Task 10); cover them in the Playwright tests.
- Replay mode: recorded LLM and Infracost responses, real sandbox, real UI.
- One Playwright flow in replay mode: prompt to READY to PR link (mocked
  GitHub).
Accept: the Playwright flow passes offline; each failure state renders.

### Task 20: Docs and fresh-clone demo
- README with the static-validation limits (section 6), architecture doc,
  ADRs for the fixed decisions, demo recording, eval results (`make eval`).
- `docker compose up` brings up the whole demo.
Accept: fresh clone to working demo in under 10 minutes, timed.

## Week 6: buffer
Fix what slipped, then P1 items in the order of blueprint section 12.
Accept: the full suite passes three times in a row; nothing in P0 is flaky.
