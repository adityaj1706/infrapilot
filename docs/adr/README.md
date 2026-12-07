# Architecture decision records

One file per decision that the rest of the system depends on. Each has the same
four parts: context, decision, alternatives, consequences. They record what was
decided and why. [../architecture.md](../architecture.md) describes how the code
works today.

| # | Decision | Status |
|---|---|---|
| [0001](0001-templates-not-llm-hcl.md) | Terraform comes from templates, never from the LLM | Accepted |
| [0002](0002-repairs-patch-the-spec.md) | Repairs patch the spec through one guarded function | Accepted |
| [0003](0003-postgres-job-queue.md) | PostgreSQL is the job queue | Accepted |
| [0004](0004-custom-state-machine.md) | A hand-written state machine, not an agent framework | Accepted |
| [0005](0005-sse-for-progress.md) | Server-Sent Events for live progress | Accepted |
| [0006](0006-read-only-sandbox-stdin-transfer.md) | Read-only sandbox; files over stdin/stdout | Accepted |
| [0007](0007-llm-validation-and-model.md) | Schema-validated LLM output; Gemini 3.6 Flash | Accepted |
| [0008](0008-repair-lock.md) | The repair lock on user-stated fields | Accepted |
| [0009](0009-approval-gate.md) | Every open finding needs a written acceptance | Accepted |
| [0010](0010-infracost-v0-10.md) | Infracost v0.10 CLI in its own container | Accepted |
| [0011](0011-github-git-data-api-and-folder-rule.md) | GitHub Git Data API, one commit, one folder | Accepted |
