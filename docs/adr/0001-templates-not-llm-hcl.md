# 0001. Terraform comes from templates, never from the LLM

Status: Accepted (blueprint section 6; invariants 1 and 2)

## Context
The product promises Terraform that is safe to review and merge. An LLM writing
HCL can invent arguments, use any resource type, emit provisioners or
`external` data sources, and give different output for the same request. None of
that can be tested ahead of time.

## Decision
The LLM produces only an `InfraSpec`: strict JSON in which every value is an
enum, a bounded integer or a name matching `^[a-z][a-z0-9-]{1,30}$`. Composable
Jinja2 templates (`app/terraform/templates/`) render it into flat `.tf` files.
The renderer is the only place HCL is made.

## Alternatives
- **The LLM writes arbitrary HCL.** Rejected: there is no allowlist, the output
  can't be tested, and injection is possible.
- **One fixed template per architecture.** Rejected: it doesn't compose. A
  bucket plus a database plus a service would each need their own template.

## Consequences
- The resource-type allowlist is part of the structure. The name regex is the
  injection defence, because no value can break out of an HCL string.
- Golden-file tests pin the output, and the same spec always gives the same
  files.
- **Cost:** coverage is narrow (network, up to 2 ECS services, 1 RDS database,
  3 buckets). Every new AWS service needs a template, a schema change and tests.
  Anything else is reported as unsupported.
