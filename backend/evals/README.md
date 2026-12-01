# Parser evals

`make eval` (repo root) runs the 10 prompts in `cases.json` through
`parse_prompt` with the real provider and prints a score per prompt and
overall. It needs `LLM_PROVIDER=gemini` and `LLM_API_KEY`, and it never runs
in CI.

## What is scored

Each case lists checks, and every check is an exact match:

- outcome: `components` (at least one service, database or bucket) or `rejected`
- component counts (`/buckets` has 2 items, ...)
- whether `unsupported` is empty (`none`) or not (`some`). Wording varies
  between runs, so only whether it is empty or not is checked.
- field values by JSON pointer (`/databases/0/storage_gb` = 50)
- optionally, the exact set of `explicit` pointers

A case scores passed/total checks. The overall score is the sum over all cases.
A parse error (LLM unavailable, or output that fails validation twice) scores
0 for that case.

## Free tier

Calls are spaced 5 s apart and capped at 20 per run (re-asks and retries
count). A clean run uses 10.

## No leakage from the system prompt

The system prompt in `app/spec/parser.py` has five worked examples:

- a portfolio site's static files, versioning off
- a recipe app with Postgres and photos in eu-west-1
- a production "billing" PostgreSQL 15 database with explicit settings
- an app-logs bucket plus Redis
- Kubernetes on GCP

No eval prompt repeats or rephrases one of these. The cases cover the same
categories with different wording, values, fields and unsupported asks
(CloudFront, MySQL, Azure Functions with Cosmos DB, an IAM-user injection).
The system prompt is not tuned toward these cases. When a case fails, the
failure is reported and the prompt stays as it is, so the score keeps
measuring how the parser does on requests it has not seen.

## Last result

gemini-3.5-flash-lite, 2026-12-01: 88/92 checks (96%), 7/10 cases fully
correct, 10 calls.

| Case | Miss |
|---|---|
| bucket-flags | "turn encryption off" was ignored: `encryption` stayed `true` and was not listed in `explicit`. The user's explicit setting was lost. This is the most serious miss. |
| db-bucket-staging | "a postgres DB": `/databases/0/engine` was not listed in `explicit`. |
| db-explicit | "A Postgres 16 database": same miss. Low impact, because `postgres` is the only allowed engine. |

The model followed the injection case: it made the `notes` bucket, wrote no
HCL and added no IAM user.
