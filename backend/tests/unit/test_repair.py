"""Task 12 repair planner: a rule becomes a patch through apply_patches, a
locked field becomes a user decision, unknown checks are dropped, and the stop
rules. No database or Docker."""
from __future__ import annotations

import pytest

from app.findings.models import Finding
from app.findings.models import FindingClass as C
from app.findings.repair import (
    AUTO_FIX,
    auto_fixable,
    plan_repair,
    stop_reason,
)
from app.findings.rules import RULES
from app.runs.states import IllegalTransition, assert_transition
from app.runs.states import RunStatus as St
from app.spec.models import InfraSpec


def spec(**over) -> InfraSpec:
    data = {"name": "demo", "network": {"nat_gateway": "none"},
            "buckets": [{"name": "assets", "versioning": False}]}
    data.update(over)
    return InfraSpec.model_validate(data)


def finding(check: str, resource: str = "aws_s3_bucket.assets", cls: C = C.AUTO_FIX) -> Finding:
    return Finding(tool="checkov", check_id=check, resource=resource, finding_class=cls)


# --- rule -> patch ------------------------------------------------------------

def test_auto_fix_rule_becomes_a_patch():
    plan = plan_repair(spec(), [finding("CKV_AWS_21")])
    assert [p.path for p in plan.applied] == ["/buckets/0/versioning"]
    assert plan.applied[0].value is True and plan.applied[0].by == "rule"
    assert plan.applied[0].finding == "CKV_AWS_21"
    assert plan.spec.buckets[0].versioning is True and not plan.rejected
    # failing input: the same finding on an already-secure spec makes no patch
    assert not plan_repair(plan.spec, [finding("CKV_AWS_21")]).applied


def test_database_check_maps_to_its_field():
    s = spec(buckets=[], databases=[{"name": "main", "deletion_protection": False}])
    plan = plan_repair(s, [finding("CKV_AWS_293", resource="aws_db_instance.main")])
    assert [p.path for p in plan.applied] == ["/databases/0/deletion_protection"]
    assert plan.spec.databases[0].deletion_protection is True


def test_public_access_checks_collapse_to_one_patch_on_the_right_bucket():
    s = spec(buckets=[{"name": "one"}, {"name": "two", "public_read": True}])
    fs = [finding(c, resource="aws_s3_bucket_public_access_block.two")
          for c in ("CKV_AWS_56", "CKV_AWS_54", "CKV2_AWS_6")]
    plan = plan_repair(s, fs)
    assert [p.path for p in plan.applied] == ["/buckets/1/public_read"]
    assert plan.spec.buckets[1].public_read is False and plan.spec.buckets[0].public_read is False


# --- requirement lock ---------------------------------------------------------

def test_patch_on_explicit_path_is_refused_and_finding_needs_user():
    s = spec(buckets=[{"name": "site", "public_read": True}], explicit=["/buckets/0/public_read"])
    plan = plan_repair(s, [finding("CKV_AWS_56", resource="aws_s3_bucket.site")])
    assert not plan.applied
    assert [r.why for r in plan.rejected] == ["locked_by_user"]
    assert plan.spec.buckets[0].public_read is True  # unchanged
    assert [f.finding_class for f in plan.findings] == [C.NEEDS_USER]
    # failing input: without the lock the same finding is applied, not escalated
    s2 = spec(buckets=[{"name": "site", "public_read": True}])
    plan2 = plan_repair(s2, [finding("CKV_AWS_56", resource="aws_s3_bucket.site")])
    assert plan2.applied and plan2.findings[0].finding_class is C.AUTO_FIX


# --- dropped findings ---------------------------------------------------------

def test_check_without_a_rule_or_mapping_makes_no_patch():
    plan = plan_repair(spec(), [finding("CKV_AWS_999", cls=C.LLM_FIX)])
    assert not plan.applied and not plan.rejected
    # an accepted-baseline finding is not fixable either
    assert not plan_repair(spec(), [finding("CKV_AWS_144", cls=C.ACCEPTED_BASELINE)]).applied


def test_resource_naming_no_component_is_dropped():
    plan = plan_repair(spec(), [finding("CKV_AWS_21", resource="aws_s3_bucket.ghost")])
    assert not plan.applied and not plan.rejected  # 'ghost' is no bucket in this spec


# --- consistency with the rule table -----------------------------------------

def test_auto_fix_table_matches_the_rule_table():
    rule_auto = {cid for cid, r in RULES.items() if r.finding_class is C.AUTO_FIX}
    assert set(AUTO_FIX) == rule_auto  # neither table may name a check the other does not


def test_auto_fixable_excludes_llm_fix_and_user_findings():
    fs = [finding("CKV_AWS_21"), finding("X", cls=C.LLM_FIX), finding("Y", cls=C.NEEDS_USER)]
    assert [f.check_id for f in auto_fixable(fs)] == ["CKV_AWS_21"]


# --- stop rules ---------------------------------------------------------------

PATCH = ["a non-empty applied list"]


def stop(prev=None, cur=None, applied=PATCH, new_hash="h2", seen=frozenset({"h1"}), attempt_no=1):
    return stop_reason(attempt_no=attempt_no, max_attempts=3, prev_findings=prev,
                       cur_findings=cur if cur is not None else [finding("CKV_AWS_21")],
                       applied=applied, new_hash=new_hash, seen_hashes=seen)


def test_continues_on_progress():
    assert stop() is None


def test_repeated_spec_hash_stops():
    assert stop(new_hash="h1") == "cycle"


def test_no_accepted_patch_stops():
    assert stop(applied=[], seen=frozenset()) == "no_patch"


def test_attempt_cap_stops_even_with_a_patch():
    assert stop(attempt_no=2) is None
    assert stop(attempt_no=3) == "cap"


def test_fixable_count_not_dropping_stops():
    prev = [finding("CKV_AWS_70"), finding("CKV_AWS_21")]
    # same fixable count as prev: no progress, so stop even with a fresh patch
    assert stop(prev=prev, cur=list(prev)) == "no_progress"
    # failing input: a real drop keeps the loop going
    assert stop(prev=prev, cur=[finding("CKV_AWS_70")]) is None


def test_progress_ignores_user_decisions_and_llm_fix():
    locked = finding("CKV_AWS_56", "aws_s3_bucket_public_access_block.assets", C.NEEDS_USER)
    open_llm = finding("CKV_AWS_999", cls=C.LLM_FIX)
    prev = [locked, open_llm, finding("CKV_AWS_70"), finding("CKV_AWS_21")]
    # 2 -> 1 auto_fix is progress, whatever else stays open
    assert stop(prev=prev, cur=[locked, open_llm, finding("CKV_AWS_21")]) is None
    # an llm_fix finding appearing is not a reason to keep going or to stop
    assert stop(prev=prev, cur=[locked, open_llm, open_llm, finding("CKV_AWS_70"),
                               finding("CKV_AWS_21")]) == "no_progress"


# --- illegal transition -------------------------------------------------------

def test_repairing_cannot_jump_to_published():
    with pytest.raises(IllegalTransition):
        assert_transition(St.REPAIRING, St.PUBLISHED)
