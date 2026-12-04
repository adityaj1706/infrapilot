"""Task 14: decisions recorded when they happen, and fixed_by_repair. No database."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.findings import rules
from app.findings.models import Decision, Finding
from app.findings.models import FindingClass as C
from app.findings.normalise import checkov_findings
from app.findings.repair import mark_stopped, patch_path, plan_repair
from app.findings.report import AttemptRecord, applied_patches, fixed_by_repair
from app.spec.models import InfraSpec

BUCKET = "aws_s3_bucket.uploads"
PAB = "aws_s3_bucket_public_access_block.uploads"


def spec_data(**bucket) -> dict:
    return {"name": "demo", "network": {"nat_gateway": "none"},
            "buckets": [{"name": "uploads", **bucket}]}


def finding(check: str, resource: str = BUCKET, cls: C = C.AUTO_FIX) -> Finding:
    return Finding(tool="checkov", check_id=check, resource=resource, finding_class=cls)


def patch(path: str, frm, to, check: str, applied: bool = True) -> dict:
    return {"attempt": 0, "path": path, "from": frm, "to": to, "by": "rule", "finding": check,
            "applied": applied}


def rec(no: int, findings: list[Finding], patches=(), validated=True, **bucket) -> AttemptRecord:
    return AttemptRecord(attempt_no=no, spec=spec_data(**bucket), findings=findings,
                         patches=list(patches), validated=validated)


# --- decisions are recorded when they happen ----------------------------------

def checkov_report(*checks: tuple[str, str]) -> str:
    failed = [{"check_id": c, "resource": r, "file_path": "/storage.tf", "check_name": c}
              for c, r in checks]
    return json.dumps({"results": {"failed_checks": failed}, "summary": {"failed": len(failed)}})


def test_normalise_records_the_rule_reason_and_a_needs_user_decision():
    fs = {f.check_id: f for f in checkov_findings(checkov_report(
        ("CKV_AWS_157", "aws_db_instance.orders"), ("CKV_AWS_19", BUCKET), ("CKV_NEW_1", BUCKET)))}
    assert fs["CKV_AWS_157"].reason == rules.RULES["CKV_AWS_157"].reason
    assert fs["CKV_AWS_157"].decision == Decision(kind="no_automatic_fix", detail=rules.NO_AUTOMATIC_FIX)
    assert fs["CKV_AWS_19"].decision is None  # auto_fix: not (yet) the user's decision
    assert fs["CKV_NEW_1"].reason == "no rule for this check" and fs["CKV_NEW_1"].decision is None


def test_a_later_rule_table_change_does_not_alter_stored_reasons(monkeypatch):
    stored = [f.model_dump(mode="json") for f in checkov_findings(
        checkov_report(("CKV_AWS_157", "aws_db_instance.orders")))]
    old_reason = stored[0]["reason"]
    monkeypatch.setitem(rules.RULES, "CKV_AWS_157", rules.Rule(C.NEEDS_USER, "high", "a new reason"))
    reread = Finding.model_validate(stored[0])
    assert reread.reason == old_reason != "a new reason"
    # failing input: a fresh classification does see the change
    fresh = checkov_findings(checkov_report(("CKV_AWS_157", "aws_db_instance.orders")))[0]
    assert fresh.reason == "a new reason"


def test_findings_stored_before_task_14_have_no_reason():
    old = {"tool": "checkov", "check_id": "CKV_AWS_157", "severity": "low", "resource": "x",
           "file": "", "message": "", "finding_class": "needs_user"}
    f = Finding.model_validate(old)
    assert f.reason is None and f.decision is None


def test_lock_records_locked_by_user():
    s = InfraSpec.model_validate({**spec_data(encryption=False), "explicit": ["/buckets/0/encryption"]})
    plan = plan_repair(s, [finding("CKV_AWS_19")])
    assert plan.findings[0].finding_class is C.NEEDS_USER
    assert plan.findings[0].decision is not None and plan.findings[0].decision.kind == "locked_by_user"


def test_prod_public_lb_rule_records_its_reason_and_decision():
    s = InfraSpec.model_validate({"name": "shop", "environment": "prod", "network": {"nat_gateway": "single"},
                                  "services": [{"name": "web", "public": True}]})
    base = finding("CKV2_AWS_28", resource="aws_lb.web", cls=C.ACCEPTED_BASELINE)
    out = rules.classify_for_spec(s, [base])[0]
    assert out.decision is not None and out.decision.kind == "prod_public_lb"
    assert out.reason == rules.PUBLIC_PROD_LB["CKV2_AWS_28"].reason
    # failing input: the same finding in dev keeps no decision
    dev = InfraSpec.model_validate({**s.model_dump(), "environment": "dev"})
    assert rules.classify_for_spec(dev, [base])[0].decision is None


@pytest.mark.parametrize("reason,words", [("cap", "attempt limit reached"), ("no_progress", "no progress"),
                                          ("no_patch", "nothing left to fix automatically"),
                                          ("cycle", "spec already tried")])
def test_mark_stopped_marks_only_open_auto_fix(reason, words):
    fs = [finding("CKV_AWS_19"), finding("CKV_AWS_157", cls=C.NEEDS_USER), finding("X", cls=C.LLM_FIX)]
    out = mark_stopped(fs, reason)
    assert out[0].decision == Decision(kind="repair_stopped", detail=f"Automatic repair stopped: {words}.")
    assert out[0].finding_class is C.AUTO_FIX  # class unchanged: progress counting is unaffected
    assert out[1].decision is None and out[2].decision is None


# --- fixed_by_repair -----------------------------------------------------------

def test_a_fixed_finding_links_to_its_patch():
    a1 = rec(1, [finding("CKV_AWS_19"), finding("CKV_AWS_18", cls=C.ACCEPTED_BASELINE)],
             [patch("/buckets/0/encryption", False, True, "CKV_AWS_19")], encryption=False)
    a2 = rec(2, [finding("CKV_AWS_18", cls=C.ACCEPTED_BASELINE)])
    [fixed] = fixed_by_repair([a1, a2], 2)
    assert fixed.finding.check_id == "CKV_AWS_19"
    assert (fixed.last_seen_attempt, fixed.fixed_in_attempt) == (1, 2)
    assert fixed.patch is not None and (fixed.patch.from_value, fixed.patch.to_value) == (False, True)
    # failing input: the first attempt itself has nothing fixed
    assert fixed_by_repair([a1, a2], 1) == []


def test_collapsed_public_access_patch_links_every_check_by_path():
    checks = ("CKV_AWS_53", "CKV_AWS_54", "CKV2_AWS_6")
    a1 = rec(1, [finding(c, resource=PAB) for c in checks],
             [patch("/buckets/0/public_read", True, False, "CKV_AWS_53")], public_read=True)
    a2 = rec(2, [])
    fixed = fixed_by_repair([a1, a2], 2)
    assert sorted(f.finding.check_id for f in fixed) == sorted(checks)
    assert all(f.patch is not None and f.patch.path == "/buckets/0/public_read" for f in fixed)


def test_a_finding_that_came_back_is_not_fixed():
    f = finding("CKV_AWS_19")
    a1 = rec(1, [f], [patch("/buckets/0/encryption", False, True, "CKV_AWS_19")])
    a2 = rec(2, [])
    a3 = rec(3, [f])
    assert fixed_by_repair([a1, a2, a3], 3) == []
    assert [x.fixed_in_attempt for x in fixed_by_repair([a1, a2, a3], 2)] == [2]


def test_uses_the_last_attempt_the_finding_was_seen_in():
    f = finding("CKV_AWS_19")
    p = patch("/buckets/0/encryption", False, True, "CKV_AWS_19")
    out = fixed_by_repair([rec(1, [f], [p]), rec(2, [f], [p]), rec(3, [])], 3)
    assert [(x.last_seen_attempt, x.fixed_in_attempt, x.patch.attempt) for x in out] == [(2, 3, 2)]


def test_an_unvalidated_target_fixes_nothing():
    a1 = rec(1, [finding("CKV_AWS_19")], [patch("/buckets/0/encryption", False, True, "CKV_AWS_19")])
    assert fixed_by_repair([a1, rec(2, [], validated=False)], 2) == []
    assert fixed_by_repair([a1], 7) == []  # no such attempt


def test_gone_without_a_matching_patch_is_listed_with_no_patch():
    a1 = rec(1, [finding("CKV_NEW_1", cls=C.LLM_FIX)],
             [patch("/buckets/0/encryption", False, True, "CKV_AWS_19")])
    [fixed] = fixed_by_repair([a1, rec(2, [])], 2)
    assert fixed.patch is None


def test_a_locked_patch_is_not_a_fix():
    a1 = rec(1, [finding("CKV_AWS_19")], [patch("/buckets/0/encryption", False, True, "CKV_AWS_19",
                                                 applied=False)])
    [fixed] = fixed_by_repair([a1, rec(2, [])], 2)
    assert fixed.patch is None
    assert applied_patches([a1]) == []


def test_patch_path_for_unknown_check_or_component_is_none():
    s = InfraSpec.model_validate(spec_data())
    assert patch_path(s, finding("CKV_AWS_19")) == "/buckets/0/encryption"
    assert patch_path(s, finding("CKV_NEW_1")) is None
    assert patch_path(s, finding("CKV_AWS_19", resource="aws_s3_bucket.other")) is None


# --- the browser demo spec ---------------------------------------------------------

DEMO = Path(__file__).parent.parent / "fixtures" / "demo" / "repair-demo.json"


def test_repair_demo_spec_has_one_auto_fix_and_one_locked_field():
    s = InfraSpec.model_validate_json(DEMO.read_text(encoding="utf-8"))
    # what Checkov 3.4.11 reported for it in the sandbox (encryption off does not fire CKV_AWS_19)
    fs = [finding("CKV_AWS_21"), finding("CKV_AWS_293", resource="aws_db_instance.orders")]
    plan = plan_repair(s, fs)
    assert [p.path for p in plan.applied] == ["/buckets/0/versioning"]
    assert [r.patch.path for r in plan.rejected] == ["/databases/0/deletion_protection"]
    assert plan.findings[1].decision is not None and plan.findings[1].decision.kind == "locked_by_user"
