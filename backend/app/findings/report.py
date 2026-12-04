"""What the run page shows about findings across attempts. Pure functions.

`fixed_by_repair` answers "which findings did repair fix?" for one attempt:
a finding present in an earlier attempt and absent from the target attempt,
linked to the applied patch that targeted it. The link is by spec path (the
field the rule sets for that finding in the attempt's spec), not by check id:
the eight public-access checks share one patch, which names only the first.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from app.findings.models import Finding
from app.findings.repair import patch_path
from app.spec.models import InfraSpec


class AppliedPatch(BaseModel):
    """A repair patch that changed the spec (from `run_attempts.patches`)."""

    attempt: int  # the attempt whose findings led to it; its result is attempt + 1
    path: str
    from_value: Any
    to_value: Any
    by: Literal["rule", "llm"]
    finding: str | None  # the check id that produced it


class FixedFinding(BaseModel):
    finding: Finding  # as stored in the last attempt that had it
    last_seen_attempt: int
    fixed_in_attempt: int
    patch: AppliedPatch | None  # None: gone after a repair, but no patch targeted it


@dataclass(frozen=True)
class AttemptRecord:
    attempt_no: int
    spec: dict[str, Any]
    findings: list[Finding]
    patches: list[dict[str, Any]]  # repair event payloads; `applied` marks committed ones
    validated: bool  # the sandbox ran to completion and its findings were stored


def applied_patches(records: list[AttemptRecord]) -> list[AppliedPatch]:
    """Every patch that changed the spec, in attempt order."""
    out = []
    for r in sorted(records, key=lambda r: r.attempt_no):
        for p in r.patches:
            if p.get("applied") is True:
                out.append(AppliedPatch(attempt=r.attempt_no, path=p["path"], from_value=p.get("from"),
                                        to_value=p.get("to"), by=p.get("by", "rule"),
                                        finding=p.get("finding")))
    return out


def _path(spec: dict[str, Any], finding: Finding) -> str | None:
    try:
        return patch_path(InfraSpec.model_validate(spec), finding)
    except ValidationError:  # a spec from an older schema: no link rather than a crash
        return None


def fixed_by_repair(records: list[AttemptRecord], target: int) -> list[FixedFinding]:
    """Findings that an earlier attempt had and attempt `target` does not.

    Empty when `target` has no validated findings yet: an attempt still being
    generated, or whose sandbox run failed, would make everything look fixed.
    Uses the LAST attempt a finding appeared in, so one that disappears and
    comes back is not counted as fixed.
    """
    by_no = {r.attempt_no: r for r in records}
    current = by_no.get(target)
    if current is None or not current.validated:
        return []
    now = {f.key for f in current.findings}
    last_seen: dict[str, tuple[AttemptRecord, Finding]] = {}
    for r in sorted((r for r in records if r.attempt_no < target and r.validated),
                    key=lambda r: r.attempt_no):
        for f in r.findings:
            if f.key not in now:
                last_seen[f.key] = (r, f)  # later attempts overwrite earlier ones

    out = []
    for r, f in last_seen.values():
        path = _path(r.spec, f)
        patch = next((p for p in applied_patches([r]) if path is not None and p.path == path), None)
        out.append(FixedFinding(finding=f, last_seen_attempt=r.attempt_no,
                                fixed_in_attempt=r.attempt_no + 1, patch=patch))
    return sorted(out, key=lambda x: (x.fixed_in_attempt, x.finding.key))
