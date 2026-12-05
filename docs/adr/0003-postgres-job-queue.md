# 0003. PostgreSQL is the job queue

Status: Accepted (blueprint sections 1 and 9; invariant 10)

## Context
Runs take 30–90 s and call slow external services, so the API must hand the work
to a worker. The system already needs PostgreSQL for runs, events and files.

## Decision
The `runs` row is the job. A worker claims it with `SELECT ... FOR UPDATE SKIP
LOCKED`, keeps a lease (`locked_by`, `heartbeat_at` every 10 s), and commits each
step's results, the status change and an event in one transaction. A run whose
heartbeat is older than 180 s is claimed again by the same query. After 3
recoveries it fails.

## Alternatives
- **Redis + Celery, RabbitMQ or SQS.** Rejected: another service to run, and the
  job state and the queue would live in different systems, so "status + results +
  event" could no longer commit atomically.

## Consequences
- A crash loses at most one step, and the step runs again (writes are upserts).
  A paused worker that lost its lease writes nothing.
- One fewer service in compose.
- **Cost:** polling (1 s when idle) and row locks are fine at this scale, not for
  thousands of jobs a second. The fix would be `LISTEN/NOTIFY` or a real broker.
