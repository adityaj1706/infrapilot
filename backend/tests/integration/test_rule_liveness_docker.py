"""Rule liveness: every `auto_fix` rule must be able to fire on our templates.

An `auto_fix` rule that Checkov never reports is dead code: the repair loop
can never act on it, yet the rules table claims the problem is covered. This
renders, for each rule, a spec where only that rule's field holds the insecure
value, runs the real sandbox, and asserts Checkov reports the check on that
component. A second scan with the field at its secure value must not report
it, or the repair could never clear the finding (the loop would stop with
`no_progress`). Retired checks (`rules.RETIRED`) get the opposite check: on
the spec where their problem would be, Checkov must stay silent, so if a
template or Checkov change revives one, this fails and says to restore it.
Needs Docker and the image (`make test-integration`).
"""
from __future__ import annotations

from functools import cache

import pytest

from app.findings.models import FindingClass
from app.findings.normalise import findings_from_result
from app.findings.repair import AUTO_FIX
from app.findings.rules import RETIRED, RULES
from app.sandbox import outcome
from app.sandbox.runner import run_sandbox
from app.spec.models import InfraSpec
from app.terraform.renderer import render

pytestmark = pytest.mark.docker

TARGET = "target"  # the component every check must be reported on

# The insecure value of each tunable field: the problem a repair is meant to fix.
PROBLEM: dict[tuple[str, str], bool | int] = {
    ("buckets", "encryption"): False,
    ("buckets", "versioning"): False,
    ("buckets", "public_read"): True,
    ("databases", "backup_days"): 0,
    ("databases", "deletion_protection"): False,
}

# The field each retired check was meant to fix (its former AUTO_FIX entry).
RETIRED_FIELD: dict[str, tuple[str, str]] = {
    "CKV_AWS_19": ("buckets", "encryption"),
    "CKV_AWS_20": ("buckets", "public_read"),
    "CKV_AWS_57": ("buckets", "public_read"),
    "CKV_AWS_53": ("buckets", "public_read"),
    "CKV_AWS_55": ("buckets", "public_read"),
}

AUTO_FIX_RULES = sorted(cid for cid, r in RULES.items() if r.finding_class is FindingClass.AUTO_FIX)


def spec_with(component: str, field: str | None = None) -> InfraSpec:
    """One component named TARGET with secure defaults, and `field` (if given) insecure."""
    item: dict = {"name": TARGET}
    if field is not None:
        item[field] = PROBLEM[(component, field)]
    return InfraSpec.model_validate({
        "name": "liveness", "network": {"nat_gateway": "none"}, component: [item],
    })


@cache
def reported(component: str, field: str | None) -> frozenset[tuple[str, str]]:
    """(check_id, resource name) pairs Checkov reports; one sandbox run per spec."""
    result = run_sandbox(render(spec_with(component, field)), 180)
    assert outcome.failure(result) is None
    return frozenset((f.check_id, f.resource.rsplit(".", 1)[-1])
                     for f in findings_from_result(result) if f.tool == "checkov")


def test_every_auto_fix_rule_has_a_problem_fixture():
    # A new auto_fix rule on a field with no PROBLEM entry must not skip the check below.
    assert {(AUTO_FIX[cid].component, AUTO_FIX[cid].field) for cid in AUTO_FIX_RULES} <= set(PROBLEM)


@pytest.mark.parametrize("check_id", AUTO_FIX_RULES)
def test_auto_fix_rule_fires_and_its_fix_clears_it(check_id):
    fix = AUTO_FIX[check_id]
    assert (check_id, TARGET) in reported(fix.component, fix.field), (
        f"{check_id} is dead: Checkov does not report it on {fix.component}.{fix.field} = "
        f"{PROBLEM[(fix.component, fix.field)]!r}; remove the rule or retire it (rules.RETIRED)"
    )
    assert (check_id, TARGET) not in reported(fix.component, None), (
        f"{check_id} still fires with {fix.field} at its secure value; the repair cannot clear it"
    )


def test_retired_checks_are_not_rules():
    assert set(RETIRED_FIELD) == set(RETIRED)
    assert not set(RETIRED) & set(RULES) and not set(RETIRED) & set(AUTO_FIX)


@pytest.mark.parametrize("check_id", sorted(RETIRED))
def test_retired_check_stays_silent_on_its_problem_spec(check_id):
    component, field = RETIRED_FIELD[check_id]
    assert (check_id, TARGET) not in reported(component, field), (
        f"{check_id} fires again on {component}.{field}: restore its rule ({RETIRED[check_id]})"
    )
