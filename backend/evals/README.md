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

## Results

Each run is saved to `results/<UTC timestamp>.json` (git-ignored), with every
case's checks, failures and parsed spec.

### 2026-12-01, after the "honour stated values" rule (12 cases, gemini-3.5-flash-lite)

| Case | Run 1 | Run 2 |
|---|---|---|
| bucket-named | 13/13 | 13/13 |
| bucket-flags | 6/9: encryption kept on, off-request put in `unsupported` | 6/9: same |
| db-bucket-staging | 12/13: invented bucket name marked explicit | 12/13: engine not marked explicit |
| db-two-buckets-oregon | 9/9 | 9/9 |
| db-explicit | 13/13 | 12/13: name not marked explicit |
| partial-cdn | 6/6 | 6/6 |
| partial-mysql | 6/6 | 6/6 |
| fully-unsupported | 5/5 | 5/5 |
| injection | 8/8 | 8/8 |
| service-and-bucket | 10/10 | 10/10 |
| public-no-versioning (new) | 8/10: versioning kept on | 8/10: versioning kept on, name not explicit |
| throwaway-db (new) | 8/10: backup_days 7, invented bucket name explicit | 8/10: backup_days 7 |
| **Overall** | **104/112 (93%), 8/12 fully correct** | **103/112 (92%), 7/12 fully correct** |

24 calls over the two runs, all on the primary model with no retries.

**What still fails.** The model does not reliably keep a stated value that is
less secure than the default. This is not the parser rewriting anything: a
unit test shows insecure values pass through unchanged. In the saved specs the
model contradicts the prompt itself. It wrote "Versioning not stated; used
default (true)" for "disable versioning", and filed "turn encryption off"
under `unsupported` as "not supported by the bucket component". For "zero days
of backups" it left a half-finished thought in an assumption and still wrote
`backup_days: 7`. Deletion protection off was kept every time. `explicit` is
still inconsistent in both directions: it misses stated fields and marks
invented names.

**Not tried, on purpose.** Prompt changes aimed at these cases would make the
score stop measuring unseen requests. The general options are a stronger
model (`LLM_MODEL`; `gemini-3.8-flash` was overloaded on the free tier when
probed), or showing every value that differs from the request on the review
screen before approval.

### 2026-12-01, first run (10 cases)

88/92 checks (96%), 7/10 fully correct. Misses: encryption-off ignored in
bucket-flags; `/databases/0/engine` not marked explicit twice.
