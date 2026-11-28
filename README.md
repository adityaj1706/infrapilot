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

## What this does not do

It never runs `terraform plan` or `apply` and holds no AWS credentials.
Output is statically validated, not proven deployable.
Behaviour that only a real apply shows is not verified, for example the
final snapshot name used on destroy, or whether AWS accepts the database
username and storage settings.
