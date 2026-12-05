# 0011. GitHub Git Data API, one commit, one folder

Status: Accepted (Task 17)

## Context
An approved run must become one reviewable PR in the user's repository. A
publish can fail halfway, be retried, or run again for a new run of the same
project. Other people may push to the same branch or folder.

## Decision
`app/integrations/github.py` uses httpx with REST API version `2026-03-10` and
the **Git Data API**:

1. blobs → one tree, based on the base commit, which also deletes stale
   generated files;
2. → one commit (skipped when the tree is unchanged);
3. → create or update the ref `infrapilot/run-<12 hex>`;
4. → reuse the open PR, or create one.

All files go under `infra/<project slug>-<project id>/`. **Only generated file
names (`OUTPUT_FILES`, `service_<name>.tf` and `README.md`) are ever deleted from
that folder**, so files a person added there are kept.

## Alternatives
- **The Contents API, one file per request.** Rejected: one commit per file, and
  a failure halfway leaves a half-written branch.
- **`git` on the worker.** Rejected: it needs a clone, a working copy on disk and
  credentials in a git config.
- **Writing at the repo root.** Rejected: it would collide with the user's own
  files.

## Consequences
- **One atomic commit per publish.** Content-addressed trees make reruns
  idempotent.
- **Concurrent pushes are kept.** A rerun builds on the branch head. A 422 on the
  ref update means the branch moved: the publisher re-reads and rebuilds once,
  then returns READY `branch_changed`.
- **Retries:** 401, 403 and 404 aren't retried. 5xx, network errors and rate
  limits get 3 retries within 60 s. Any failure returns the run to READY with the
  error.
- **Cost:** more API calls per publish than the Contents API, which was
  acceptable at one PR per approval.
