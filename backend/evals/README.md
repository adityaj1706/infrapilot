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

### All runs (2026-12-01)

The stated insecure values counted here: public read (twice), encryption
off, versioning off, deletion protection off, and 0 backup days. That is 6
per 12-case run, and 2 in run 0 (public read and encryption off).

| Run | Model | Prompt / schema | bucket-flags | public-no-versioning | throwaway-db | Stated insecure values replaced | Overall |
|---|---|---|---|---|---|---|---|
| 0 | 3.5-flash-lite | first prompt, full schema (10 cases) | 7/9 encryption on | — | — | 1/2 | 88/92 (96%), 7/10 |
| 1 | 3.5-flash-lite | + "honour stated values" rule | 6/9 encryption on, put in unsupported | 8/10 versioning on | 8/10 backups 7 | 3/6 | 104/112 (93%), 8/12 |
| 2 | 3.5-flash-lite | same as run 1 | 6/9 same | 8/10 same | 8/10 same | 3/6 | 103/112 (92%), 7/12 |
| 3 | 3.5-flash-lite | + schema without `default` keywords | 6/9 same | 8/10 same | 8/10 same | 3/6 | 105/112 (94%), 9/12 |
| 4 | **3.6-flash** | same as run 3 | **9/9** | **10/10** | **10/10** | **0/6** | **112/112 (100%), 12/12** |

Calls: 10, 12, 12, 12 and 14 (run 4 had one 429 retry and one re-ask).

**Schema `default` hypothesis (run 3): not supported.** Removing all 22
`default` keywords left the three stated-value cases failing exactly as
before. The model still wrote encryption on, versioning on and 7 days of
backups. The small overall gain came from the `explicit` checks, which vary
from run to run. A counter-hint was already in the data: deletion protection
has a secure default too, and Flash-Lite kept "off" every time. The stripped
schema is still sent, because it is the configuration run 4 was measured
with. Pydantic applies the defaults either way.

**Stronger model (run 4): fixed it in this run.** `gemini-3.6-flash` is the
next Flash model that Google's docs list as Stable and free-tier. It kept
every stated value and marked each one explicit. That is one run, so it shows
the model *can* do this, not that it always will. It is now the default
`LLM_MODEL`. It also hit one 429 (rate limit) on the free tier, which the
retry absorbed.

No prompt change was aimed at a specific case in any run.

### Why the earlier runs failed

In the saved specs, Flash-Lite contradicted the prompt. It wrote "Versioning
not stated; used default (true)" for "disable versioning", and filed "turn
encryption off" under `unsupported` as "not supported by the bucket
component". For zero days of backups it left a half-finished thought in an
assumption and still wrote `backup_days: 7`. The parser never rewrites
values; a unit test shows insecure values pass through unchanged.
