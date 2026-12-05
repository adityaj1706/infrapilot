# 0009. Every open finding needs a written acceptance

Status: Accepted (Task 14 decision, built in Task 16)

## Context
Publishing is the only external side effect. A PR that ships known findings
without anyone looking at them would make "policy-checked" meaningless.
Severity alone is a poor filter: a medium finding (HTTP only, no certificate)
can matter more than a low one.

## Decision
`POST /runs/{id}/approve` requires exactly one acceptance, with a non-blank
reason of at most 500 characters, for every finding on the latest attempt that
isn't `accepted_baseline`. That covers `needs_user`, still-open `auto_fix` and
`llm_fix`, whatever the severity. Missing, blank, duplicate or unmatched
acceptances give 409 `approval_incomplete`, and nothing is written. On success,
READY → PUBLISHING and the acceptance snapshot are committed in one transaction
under a row lock. The reasons go into the PR body.

## Alternatives
- **One "approve" button.** Rejected: it records no decision.
- **Block only high severity.** Rejected: it lets real problems through without
  a word.

## Consequences
- Every finding that ships has a recorded reason that reviewers can read in the
  PR.
- **Cost:** a run with many findings means more typing. The UI has a reason box
  per blocker.
- Approve is refused while another run of the project is active
  (`run_active`), and when the project has no repository (`no_github_repo`).
