"""What the run page shows about findings across attempts. Pure functions.

A finding present in an earlier attempt and absent from the target attempt
has disappeared. `fixed_by_repair` keeps the ones linked to the applied patch
that targeted them; `no_longer_reported` keeps the rest, which no patch can
be credited for. The link is by spec path (the field the rule sets for that
finding in the attempt's spec), not by check id: the eight public-access
checks share one patch, which names only the first.

Both are empty unless the target attempt's scan completed (`scan_completed`):
findings missing from a scan that never finished were simply not looked for.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from app.findings.models import Finding
from app.findings.normalise import NormaliseError, findings_from_result
from app.findings.repair import patch_path
from app.sandbox import outcome as sandbox_outcome
from app.sandbox.runner import SandboxResult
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
    patch: AppliedPatch  # the applied patch on the field this finding's rule sets


class GoneFinding(BaseModel):
    """Disappeared, but no applied patch targeted it: "no longer reported", never "fixed"."""

    finding: Finding
    last_seen_attempt: int
    gone_in_attempt: int


def scan_completed(tool_results: dict[str, Any] | None) -> bool:
    """True only if the attempt's scan finished and its report was readable: the
    same two checks the worker's VALIDATING applies before it trusts findings.
    fmt, init and validate passed, Checkov ran to completion with readable
    counts (`sandbox.outcome.failure`), and its report normalises."""
    if tool_results is None:
        return False
    try:
        result = SandboxResult.model_validate(tool_results)
    except ValidationError:
        return False
    if sandbox_outcome.failure(result) is not None:
        return False
    try:
        findings_from_result(result)
    except NormaliseError:
        return False
    return True


@dataclass(frozen=True)
class AttemptRecord:
    attempt_no: int
    spec: dict[str, Any]
    findings: list[Finding]
    patches: list[dict[str, Any]]  # repair event payloads; `applied` marks committed ones
    validated: bool  # scan_completed(tool_results): findings missing here were really looked for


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


def _disappeared(records: list[AttemptRecord], target: int
                 ) -> list[tuple[AttemptRecord, Finding, AppliedPatch | None]]:
    """(last attempt it was seen in, the finding, the applied patch on its field
    in that attempt or None) for each finding absent from `target`.

    Empty unless `target` completed its scan. Uses the LAST earlier completed
    attempt a finding appeared in, so one that disappears and comes back is
    judged only by its latest disappearance.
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
        # applied_patches drops rejected (e.g. locked) patches: a refused patch is never a fix
        patch = next((p for p in applied_patches([r]) if path is not None and p.path == path), None)
        out.append((r, f, patch))
    return out


def fixed_by_repair(records: list[AttemptRecord], target: int) -> list[FixedFinding]:
    """Disappeared findings linked to the applied patch that targeted them."""
    out = [FixedFinding(finding=f, last_seen_attempt=r.attempt_no, fixed_in_attempt=r.attempt_no + 1,
                        patch=p)
           for r, f, p in _disappeared(records, target) if p is not None]
    return sorted(out, key=lambda x: (x.fixed_in_attempt, x.finding.key))


def no_longer_reported(records: list[AttemptRecord], target: int) -> list[GoneFinding]:
    """Disappeared findings that no applied patch targeted."""
    out = [GoneFinding(finding=f, last_seen_attempt=r.attempt_no, gone_in_attempt=r.attempt_no + 1)
           for r, f, p in _disappeared(records, target) if p is None]
    return sorted(out, key=lambda x: (x.gone_in_attempt, x.finding.key))
