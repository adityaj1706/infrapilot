# 0002. Repairs patch the spec through one guarded function

Status: Accepted (blueprint section 5; invariant 3)

## Context
Template output doesn't break syntactically, so the useful repairs are for
policy findings (versioning off, public access, no backups). Editing the
generated `.tf` files would throw away the guarantee from ADR 0001.

## Decision
A repair is a JSON patch to the spec, never an edit to a file. Every patch goes
through `app.spec.patches.apply_patches`, which:

1. allows only paths in a closed `TUNABLE` list (bucket encryption, versioning
   and public read; database multi-AZ, backup days, deletion protection and
   storage);
2. refuses paths the user stated (ADR 0008);
3. re-validates the spec.

The patched spec is rendered again by the same templates.

## Alternatives
- **Let a script or the LLM edit the HCL.** Rejected: the output would no longer
  come from tested templates.
- **An open patch vocabulary.** Rejected: a repair could then change anything,
  including what the user asked for.

## Consequences
- Repaired output is still template output and still golden-testable.
- A finding that no tunable field can fix stays open and becomes the user's
  decision.
- Adding a tunable path is a deliberate change with its own test.
- The loop is capped at 3 attempts and stops on `no_progress`, `no_patch` or
  `cycle` (a spec hash it has already tried).
