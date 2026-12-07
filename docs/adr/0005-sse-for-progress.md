# 0005. Server-Sent Events for live progress

Status: Accepted (blueprint section 9)

## Context
The run page shows each step as it happens. Progress only flows from server to
browser. Approve and cancel are ordinary POSTs.

## Decision
`GET /runs/{id}/events` is an SSE stream that tails the `run_events` table (polled
every 0.5 s, with a 15 s keepalive). Each event's id is its `run_events.id`, so the
browser's automatic reconnect sends `Last-Event-ID` and resumes exactly where it
stopped. `event: end` closes the stream at READY or a terminal state.

## Alternatives
- **WebSockets.** Rejected: two-way, with no need for it, and you have to write
  reconnects and resume yourself.
- **Polling the run.** Rejected: it's slower to show changes, misses
  intermediate events and costs more requests.

## Consequences
- Plain HTTP that works through ordinary proxies, and the browser reconnects by
  itself.
- The event table is the timeline and the audit trail at once.
- **Cost:** each open stream polls the database. That's fine for one user, and
  `LISTEN/NOTIFY` would be the next step.
