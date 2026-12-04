"""Rule-driven repair: an `auto_fix` finding becomes a spec patch.

A finding names a Checkov check and a resource (for example
`aws_s3_bucket.uploads`). The `AUTO_FIX` table maps the check to the spec
field a repair should set and the value to set it to; the resource's name,
the part after the last dot, locates the component in the spec. Each such
finding becomes a `Patch`, and every patch is handed to
`app.spec.patches.apply_patches` (CLAUDE.md invariant 3), which enforces the
tunable list, the requirement lock and the schema. Nothing here writes HCL or
touches the spec except through that function.

A patch refused because its path is locked by the user turns the finding into
a `needs_user` decision (reclassified below); the patch is never applied.

`AUTO_FIX` must stay in step with the `auto_fix` entries in `rules.py`; a test
(`tests/unit/test_repair.py`) fails if the two disagree. There is no LLM
repair in P0, so `llm_fix` findings (no rule) are left open (blueprint 5, P1).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.findings.models import Decision, Finding, FindingClass
from app.findings.rules import classify
from app.spec.models import InfraSpec
from app.spec.patches import Patch, Rejected, apply_patches

C = FindingClass
Component = Literal["buckets", "databases"]


@dataclass(frozen=True)
class Fix:
    """The spec field and value that clears a Checkov check."""

    component: Component
    field: str
    value: bool | int


# One entry per `auto_fix` check in rules.py. The value is the secure default
# the field should hold; applying it is a no-op (dropped as `no_change`) when
# the field already has it, so a patch is only ever a real change.
AUTO_FIX: dict[str, Fix] = {
    # buckets: /buckets/N/{encryption,versioning,public_read}
    "CKV_AWS_19": Fix("buckets", "encryption", True),
    "CKV_AWS_21": Fix("buckets", "versioning", True),
    "CKV_AWS_53": Fix("buckets", "public_read", False),
    "CKV_AWS_54": Fix("buckets", "public_read", False),
    "CKV_AWS_55": Fix("buckets", "public_read", False),
    "CKV_AWS_56": Fix("buckets", "public_read", False),
    "CKV2_AWS_6": Fix("buckets", "public_read", False),
    "CKV_AWS_70": Fix("buckets", "public_read", False),
    "CKV_AWS_20": Fix("buckets", "public_read", False),
    "CKV_AWS_57": Fix("buckets", "public_read", False),
    # databases: /databases/N/{backup_days,deletion_protection}
    "CKV_AWS_133": Fix("databases", "backup_days", 7),
    "CKV_AWS_293": Fix("databases", "deletion_protection", True),
}


LOCKED = Decision(kind="locked_by_user",
                  detail="You stated this value in your request, so automatic repair may not change it.")


@dataclass
class RepairPlan:
    spec: InfraSpec  # the spec after apply_patches (unchanged if nothing applied)
    applied: list[Patch]
    rejected: list[Rejected]
    findings: list[Finding]  # `cur`, with locked-by-user ones reclassified needs_user


def auto_fixable(findings: list[Finding]) -> list[Finding]:
    """Findings a rule can patch. Narrower than `models.fixable`, which also
    counts `llm_fix`: with no LLM repairer in P0, only these drive the loop."""
    return [f for f in findings if f.finding_class is C.AUTO_FIX]


def _resource_name(resource: str) -> str:
    """The Terraform resource name: the part after the last dot.

    Our templates give every resource for a bucket or database the component's
    own name (`aws_s3_bucket.uploads`, `aws_s3_bucket_public_access_block.uploads`),
    so the name after the dot is the spec component's name.
    """
    return resource.rsplit(".", 1)[-1]


def _index(spec: InfraSpec, component: Component, resource: str) -> int | None:
    name = _resource_name(resource)
    items = spec.buckets if component == "buckets" else spec.databases
    for i, item in enumerate(items):
        if item.name == name:
            return i
    return None


def patch_path(spec: InfraSpec, finding: Finding) -> str | None:
    """The spec field a rule repair of this finding sets, or None if no rule
    maps it or its resource names no component in `spec`. Also used to link a
    fixed finding to the patch that fixed it (`app.findings.report`)."""
    fix = AUTO_FIX.get(finding.check_id)
    if fix is None:
        return None
    idx = _index(spec, fix.component, finding.resource)
    if idx is None:
        return None
    return f"/{fix.component}/{idx}/{fix.field}"


def _candidate_patches(spec: InfraSpec, findings: list[Finding]) -> tuple[list[Patch], dict[str, list[str]]]:
    """One patch per field to fix (deduplicated by path), plus the finding keys
    each path covers. The eight public-access checks collapse to one patch."""
    by_path: dict[str, dict] = {}
    for f in findings:
        if f.finding_class is not C.AUTO_FIX:
            continue
        path = patch_path(spec, f)
        if path is None:  # no field mapping, or the resource names no component
            continue
        entry = by_path.setdefault(path, {"value": AUTO_FIX[f.check_id].value, "check": f.check_id,
                                          "keys": []})
        entry["keys"].append(f.key)
    patches = [
        Patch(path=path, value=e["value"], by="rule", finding=e["check"],
              reason=classify(e["check"]).reason)
        for path, e in by_path.items()
    ]
    return patches, {path: e["keys"] for path, e in by_path.items()}


def plan_repair(spec: InfraSpec, findings: list[Finding]) -> RepairPlan:
    """Build patches for the auto_fix findings, apply them through the guards,
    and reclassify any finding whose patch was refused for being user-locked."""
    patches, path_keys = _candidate_patches(spec, findings)
    result = apply_patches(spec, patches)
    locked_paths = {r.patch.path for r in result.rejected if r.why == "locked_by_user"}
    locked_keys = {key for path in locked_paths for key in path_keys.get(path, [])}
    new_findings = [
        f.model_copy(update={"finding_class": C.NEEDS_USER, "decision": LOCKED})
        if f.key in locked_keys else f
        for f in findings
    ]
    return RepairPlan(spec=result.spec, applied=result.applied, rejected=result.rejected,
                      findings=new_findings)


StopReason = Literal["cap", "no_progress", "no_patch", "cycle"]

# Plain words for each stop reason. The frontend's timeline has its own copy
# (src/lib/timeline.ts) for the repair_stopped event.
STOP_WORDS: dict[str, str] = {
    "cap": "attempt limit reached",
    "no_progress": "no progress",
    "no_patch": "nothing left to fix automatically",
    "cycle": "spec already tried",
}


def mark_stopped(findings: list[Finding], reason: StopReason) -> list[Finding]:
    """Record on each still-open auto_fix finding that the loop stopped before
    fixing it: it is now the user's decision. The class stays auto_fix, so
    progress counting is unchanged."""
    decision = Decision(kind="repair_stopped", detail=f"Automatic repair stopped: {STOP_WORDS[reason]}.")
    return [f.model_copy(update={"decision": decision}) if f.finding_class is C.AUTO_FIX else f
            for f in findings]


def stop_reason(
    *,
    attempt_no: int,
    max_attempts: int,
    prev_findings: list[Finding] | None,
    cur_findings: list[Finding],
    applied: list[Patch],
    new_hash: str,
    seen_hashes: frozenset[str] | set[str],
) -> StopReason | None:
    """None to keep repairing (REPAIRING -> GENERATING), else why to stop (-> ESTIMATING).

    Both finding lists must already be through `plan_repair` (a locked finding is
    needs_user in each), so progress compares like with like. Progress counts
    `auto_fixable` findings only: with no LLM repairer in P0, `llm_fix` findings
    can never drop, and counting them would only hide real progress.
    """
    if attempt_no >= max_attempts:
        return "cap"
    if prev_findings is not None and not len(auto_fixable(cur_findings)) < len(auto_fixable(prev_findings)):
        return "no_progress"
    if not applied:
        return "no_patch"
    if new_hash in seen_hashes:
        return "cycle"
    return None
