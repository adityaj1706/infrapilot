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
cd backend && .venv/bin/python -m app.runs.worker      # 2: worker (needs Docker + make sandbox)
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
| 3 | sandbox problem: SandboxError, Docker unavailable, timeout, out of memory, or the Checkov scan did not complete |
| 130 | interrupted with Ctrl+C |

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

## What this does not do

It never runs `terraform plan` or `apply` and holds no AWS credentials.
Output is statically validated, not proven deployable.
Behaviour that only a real apply shows is not verified, for example the
final snapshot name used on destroy, or whether AWS accepts the database
username and storage settings.
