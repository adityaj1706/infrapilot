# 0008. The repair lock on user-stated fields

Status: Accepted (blueprint section 5 "field provenance"; invariant 3)

## Context
A security repair can quietly undo a request. Turning versioning on is a fine
default, but not if the user asked for it off. A prompt instruction ("don't
change what the user said") isn't a guarantee.

## Decision
The parser records the JSON pointers the user stated (`explicit`).
`apply_patches` refuses any patch to such a path or a path under it
(`locked_by_user`). The repair planner (`app/findings/repair.py`) is the one place
that turns a locked patch into a `needs_user` finding with a `repair` event, so
the conflict reaches the person instead of being resolved silently.

## Alternatives
- **Trust a prompt instruction.** Rejected: not enforceable.
- **Never repair.** Rejected: most findings in practice are safe defaults the
  user never mentioned.

## Consequences
- What the user stated always survives repair, and the UI shows locked findings
  as decisions with their reason.
- It depends on the model's `explicit` list being right (ADR 0007).
- The lock lives in a shared contract (`app/spec/patches.py`). Loosening it needs
  the user's agreement.
