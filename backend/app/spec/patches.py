"""The only way a repair may change a spec.

Three guards, all enforced here in code rather than in a prompt:
  1. Closed vocabulary: only paths matching TUNABLE may be set.
  2. Requirement lock: paths the user stated explicitly cannot be changed.
  3. Schema: the patched spec must still be a valid InfraSpec.
"""
from __future__ import annotations

import copy
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from .models import InfraSpec, resolve_pointer, split_pointer

# Fields a repair is allowed to set. Extend deliberately, with a test.
TUNABLE: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p)
    for p in (
        r"^/buckets/\d+/(encryption|versioning|public_read)$",
        r"^/databases/\d+/(multi_az|backup_days|deletion_protection|storage_gb)$",
    )
)

RejectReason = Literal["not_tunable", "locked_by_user", "no_such_path", "invalid_value", "no_change"]


class Patch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    value: Any
    reason: str = ""
    by: Literal["rule", "llm"] = "rule"
    finding: str | None = None


class Rejected(BaseModel):
    patch: Patch
    why: RejectReason


class PatchResult(BaseModel):
    spec: InfraSpec
    applied: list[Patch]
    rejected: list[Rejected]


def is_tunable(path: str) -> bool:
    return any(p.match(path) for p in TUNABLE)


def is_locked(path: str, explicit: list[str]) -> bool:
    """True if path is an explicit pointer or lies beneath one.

    "/buckets/0" locks "/buckets/0/encryption" but not "/buckets/01/x".
    """
    return any(path == e or path.startswith(e + "/") for e in explicit)


def apply_patches(spec: InfraSpec, patches: list[Patch]) -> PatchResult:
    """Apply each acceptable patch; report the rest with a reason.

    Patches are applied one at a time so one bad patch cannot block others.
    The input spec is never mutated.
    """
    current = spec
    applied: list[Patch] = []
    rejected: list[Rejected] = []

    for patch in patches:
        why = _check(current, patch)
        if why is None:
            candidate = _set(current, patch)
            if candidate is None:
                why = "invalid_value"
            else:
                current = candidate
                applied.append(patch)
                continue
        rejected.append(Rejected(patch=patch, why=why))

    return PatchResult(spec=current, applied=applied, rejected=rejected)


def _check(spec: InfraSpec, patch: Patch) -> RejectReason | None:
    if not is_tunable(patch.path):
        return "not_tunable"
    if is_locked(patch.path, spec.explicit):
        return "locked_by_user"
    try:
        old = resolve_pointer(spec.model_dump(), patch.path)
    except ValueError:
        return "no_such_path"
    # bool is a subclass of int in Python: 1 == True. Compare types too.
    if type(old) is type(patch.value) and old == patch.value:
        return "no_change"
    return None


def _set(spec: InfraSpec, patch: Patch) -> InfraSpec | None:
    data = copy.deepcopy(spec.model_dump())
    parts = split_pointer(patch.path)
    target = data
    for part in parts[:-1]:
        target = target[int(part)] if isinstance(target, list) else target[part]
    old = target[parts[-1]]
    # Reject type changes outright (e.g. "true" or 1 for a boolean) instead of
    # relying on Pydantic's lenient coercion.
    if type(old) is not type(patch.value):
        return None
    target[parts[-1]] = patch.value
    try:
        return InfraSpec.model_validate(data)
    except ValidationError:
        return None
