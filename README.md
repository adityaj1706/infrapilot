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
(`gemini-3.5-flash-lite` by default, set with `LLM_MODEL`). Put a free key from
Google AI Studio in `.env` as `LLM_API_KEY`. With `LLM_PROVIDER=gemini` and no
key, the worker refuses to start. `LLM_PROVIDER=fake` needs no key and parses
every prompt to a fixed demo spec. A whole parse gets one time budget (`LLM_DEADLINE_S`,
default 60 s), and `LLM_FALLBACK_MODEL` (optional) is tried once if the main
model keeps failing.

```
make db migrate seed
cd backend && .venv/bin/python -m app.runs.worker &
.venv/bin/python -m app.runs.enqueue --prompt "a private bucket called release-artifacts and a Postgres database"
```

- Supported today: S3 buckets and one PostgreSQL database (plus the network).
  The parser also understands API/service requests, but **the service template
  does not exist yet**, so such runs fail in GENERATING with "API/service
  components are not supported yet; buckets and PostgreSQL databases are".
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
`possible_secret`. The check is deliberately narrow: it is not a scanner.

**Known parser gap:** the model sometimes replaces a value you stated that is
less secure than the default (encryption off, versioning off, 0 backup days)
with the default. Check the parsed spec before approving
(`backend/evals/README.md`).

## What this does not do

It never runs `terraform plan` or `apply` and holds no AWS credentials.
Output is statically validated, not proven deployable.
Behaviour that only a real apply shows is not verified, for example the
final snapshot name used on destroy, or whether AWS accepts the database
username and storage settings.
