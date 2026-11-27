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

## What this does not do

It never runs `terraform plan` or `apply` and holds no AWS credentials.
Output is statically validated, not proven deployable.
Behaviour that only a real apply shows is not verified, for example the
final snapshot name used on destroy, or whether AWS accepts the database
username and storage settings.
