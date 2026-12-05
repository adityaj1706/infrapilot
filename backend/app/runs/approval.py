"""The approval gate: which open findings a user must accept, and whether they did. Pure.

A blocker is every finding on the run's latest attempt that is not
`accepted_baseline`, whatever its severity (decided in Task 14): needs_user,
auto_fix left open when repair stopped, llm_fix with no rule, and internal
(which a READY run cannot have, but would block too). Each blocker needs
exactly one acceptance, matched on (check_id, resource), with a non-blank
reason. An acceptance that matches no blocker is an error, not ignored: the
user is accepting something that is not there, probably an older view.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict, Field

from app.findings.models import Finding, FindingClass

MAX_REASON_CHARS = 500
MAX_ACCEPTANCES = 200


class FindingRef(BaseModel):
    check_id: str
    resource: str


class AcceptedFinding(BaseModel):
    """One accepted blocker as stored on the run: a snapshot taken at approval,
    so the PR description needs nothing but the run row."""

    model_config = ConfigDict(extra="forbid")

    tool: str
    check_id: str
    resource: str
    severity: str
    message: str
    reason: str  # trimmed, plain text; escaped only where it is output


class Approval(BaseModel):
    """`runs.accepted_findings`: what the user accepted, for which attempt."""

    model_config = ConfigDict(extra="forbid")

    attempt: int
    findings: list[AcceptedFinding] = Field(default_factory=list)


@dataclass(frozen=True)
class Acceptance:
    check_id: str
    resource: str
    reason: str  # as sent; trimmed here


@dataclass
class GateResult:
    missing: list[FindingRef] = field(default_factory=list)  # blocker with no acceptance
    blank: list[FindingRef] = field(default_factory=list)  # acceptance whose reason is blank
    duplicate: list[FindingRef] = field(default_factory=list)  # more than one acceptance
    unmatched: list[FindingRef] = field(default_factory=list)  # acceptance for no open blocker
    accepted: list[AcceptedFinding] = field(default_factory=list)  # filled only when ok

    @property
    def ok(self) -> bool:
        return not (self.missing or self.blank or self.duplicate or self.unmatched)


def blockers(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.finding_class != FindingClass.ACCEPTED_BASELINE]


def _ref(check_id: str, resource: str) -> FindingRef:
    return FindingRef(check_id=check_id, resource=resource)


def check_approval(findings: list[Finding], acceptances: list[Acceptance]) -> GateResult:
    open_ = blockers(findings)
    keys = {(f.check_id, f.resource) for f in open_}
    counts = Counter((a.check_id, a.resource) for a in acceptances)
    by_key = {(a.check_id, a.resource): a for a in acceptances}
    result = GateResult()
    seen: set[tuple[str, str]] = set()
    for a in acceptances:  # in request order, each problem reported once
        k = (a.check_id, a.resource)
        if k in seen:
            continue
        seen.add(k)
        if k not in keys:
            result.unmatched.append(_ref(*k))
        elif counts[k] > 1:
            result.duplicate.append(_ref(*k))
        elif not a.reason.strip():
            result.blank.append(_ref(*k))
    for f in open_:
        k = (f.check_id, f.resource)
        if k not in by_key and _ref(*k) not in result.missing:
            result.missing.append(_ref(*k))
    if result.ok:
        result.accepted = [
            AcceptedFinding(tool=f.tool, check_id=f.check_id, resource=f.resource, severity=f.severity,
                            message=f.message, reason=by_key[(f.check_id, f.resource)].reason.strip())
            for f in open_
        ]
    return result


def describe(result: GateResult) -> str:
    """One plain sentence for the 409 message."""
    parts = []
    if n := len(result.missing) + len(result.blank):
        parts.append(f"{n} open finding{'s' if n != 1 else ''} need{'s' if n == 1 else ''} a written reason")
    if n := len(result.duplicate):
        parts.append(f"{n} finding{'s' if n != 1 else ''} accepted more than once")
    if n := len(result.unmatched):
        parts.append(f"{n} acceptance{'s' if n != 1 else ''} match{'es' if n == 1 else ''} no open finding")
    return "; ".join(parts)
