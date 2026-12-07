# 0004. A hand-written state machine, not an agent framework

Status: Accepted (blueprint section 1; invariants 4 and 10)

## Context
A run is one linear flow with one loop (generate → validate → repair) and a pause
for human approval. Its state has to survive crashes and be visible in the UI.

## Decision
`app/runs/states.py` holds a `RunStatus` enum, a transition table, the ACTIVE and
TERMINAL sets, and `assert_transition`. Every status change goes through it, in
the same transaction as its event. The state is stored on the run row.

## Alternatives
- **LangGraph or another agent framework.** Rejected: it brings a dependency,
  hidden control flow and its own checkpointing for a flow that fits in one small
  table.

## Consequences
- Every legal and illegal transition is unit-tested. Cancel works from any
  non-terminal state except PUBLISHING (a half-made PR would be worse).
- A partial unique index uses ACTIVE ("one active run per project"), and each
  migration freezes its own copy of the lists, with a drift test.
- **Cost:** there's no built-in graph visualisation or branching. A multi-agent
  graph would need a redesign.
