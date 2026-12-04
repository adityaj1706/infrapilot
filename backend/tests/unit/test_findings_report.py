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
from app.findings.report import (
    AttemptRecord,
    applied_patches,
    fixed_by_repair,
    no_longer_reported,
    scan_completed,
)
from app.sandbox.runner import SandboxResult, StepResult
from app.spec.models import InfraSpec

BUCKET = "aws_s3_bucket.uploads"
PAB = "aws_s3_bucket_public_access_block.uploads"
DB = "aws_db_instance.orders"


def spec_data(**bucket) -> dict:
    return {"name": "demo", "network": {"nat_gateway": "none"},
            "buckets": [{"name": "uploads", **bucket}], "databases": [{"name": "orders"}]}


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
    return json.dumps({"results": {"failed_checks": failed},
                       "summary": {"passed": 0, "failed": len(failed), "parsing_errors": 0}})


def test_normalise_records_the_rule_reason_and_a_needs_user_decision():
    fs = {f.check_id: f for f in checkov_findings(checkov_report(
        ("CKV_AWS_157", "aws_db_instance.orders"), ("CKV_AWS_21", BUCKET), ("CKV_NEW_1", BUCKET)))}
    assert fs["CKV_AWS_157"].reason == rules.RULES["CKV_AWS_157"].reason
    assert fs["CKV_AWS_157"].decision == Decision(kind="no_automatic_fix", detail=rules.NO_AUTOMATIC_FIX)
    assert fs["CKV_AWS_21"].decision is None  # auto_fix: not (yet) the user's decision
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
    s = InfraSpec.model_validate({**spec_data(versioning=False), "explicit": ["/buckets/0/versioning"]})
    plan = plan_repair(s, [finding("CKV_AWS_21")])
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
    fs = [finding("CKV_AWS_21"), finding("CKV_AWS_157", cls=C.NEEDS_USER), finding("X", cls=C.LLM_FIX)]
    out = mark_stopped(fs, reason)
    assert out[0].decision == Decision(kind="repair_stopped", detail=f"Automatic repair stopped: {words}.")
    assert out[0].finding_class is C.AUTO_FIX  # class unchanged: progress counting is unaffected
    assert out[1].decision is None and out[2].decision is None


# --- fixed_by_repair -----------------------------------------------------------

def test_a_fixed_finding_links_to_its_patch():
    a1 = rec(1, [finding("CKV_AWS_21"), finding("CKV_AWS_18", cls=C.ACCEPTED_BASELINE)],
             [patch("/buckets/0/versioning", False, True, "CKV_AWS_21")], versioning=False)
    a2 = rec(2, [finding("CKV_AWS_18", cls=C.ACCEPTED_BASELINE)])
    [fixed] = fixed_by_repair([a1, a2], 2)
    assert fixed.finding.check_id == "CKV_AWS_21"
    assert (fixed.last_seen_attempt, fixed.fixed_in_attempt) == (1, 2)
    assert fixed.patch is not None and (fixed.patch.from_value, fixed.patch.to_value) == (False, True)
    # failing input: the first attempt itself has nothing fixed
    assert fixed_by_repair([a1, a2], 1) == []


def test_collapsed_public_access_patch_links_every_check_by_path():
    checks = ("CKV_AWS_56", "CKV_AWS_54", "CKV2_AWS_6")
    a1 = rec(1, [finding(c, resource=PAB) for c in checks],
             [patch("/buckets/0/public_read", True, False, "CKV_AWS_56")], public_read=True)
    a2 = rec(2, [])
    fixed = fixed_by_repair([a1, a2], 2)
    assert sorted(f.finding.check_id for f in fixed) == sorted(checks)
    assert all(f.patch is not None and f.patch.path == "/buckets/0/public_read" for f in fixed)


def test_a_finding_that_came_back_is_not_fixed():
    f = finding("CKV_AWS_21")
    a1 = rec(1, [f], [patch("/buckets/0/versioning", False, True, "CKV_AWS_21")])
    a2 = rec(2, [])
    a3 = rec(3, [f])
    assert fixed_by_repair([a1, a2, a3], 3) == []
    assert no_longer_reported([a1, a2, a3], 3) == []
    assert [x.fixed_in_attempt for x in fixed_by_repair([a1, a2, a3], 2)] == [2]


def test_a_finding_that_came_back_is_credited_to_its_last_disappearance():
    # present in 1, gone in 2, back in 3, gone in 4: fixed in 4 by attempt 3's patch, not attempt 1's
    f = finding("CKV_AWS_21")
    p1 = {**patch("/buckets/0/versioning", False, True, "CKV_AWS_21"), "attempt": 1}
    p3 = {**patch("/buckets/0/versioning", False, True, "CKV_AWS_21"), "attempt": 3}
    records = [rec(1, [f], [p1]), rec(2, []), rec(3, [f], [p3]), rec(4, [])]
    [fixed] = fixed_by_repair(records, 4)
    assert (fixed.last_seen_attempt, fixed.fixed_in_attempt, fixed.patch.attempt) == (3, 4, 3)


def test_patches_across_four_attempts_each_link_to_their_own_attempt():
    pab = [finding(c, resource=PAB) for c in ("CKV_AWS_56", "CKV2_AWS_6")]
    bak, ver = finding("CKV_AWS_133", resource=DB), finding("CKV_AWS_21")
    records = [
        rec(1, [bak, ver, *pab], [patch("/databases/0/backup_days", 0, 7, "CKV_AWS_133")]),
        rec(2, [ver, *pab], [patch("/buckets/0/versioning", False, True, "CKV_AWS_21")]),
        rec(3, pab, [patch("/buckets/0/public_read", True, False, "CKV_AWS_56")]),
        rec(4, []),
    ]
    got = [(x.finding.check_id, x.fixed_in_attempt, x.patch.path) for x in fixed_by_repair(records, 4)]
    assert got == [("CKV_AWS_133", 2, "/databases/0/backup_days"), ("CKV_AWS_21", 3, "/buckets/0/versioning"),
                   ("CKV2_AWS_6", 4, "/buckets/0/public_read"), ("CKV_AWS_56", 4, "/buckets/0/public_read")]
    assert no_longer_reported(records, 4) == []
    # at attempt 3 only the first two are fixed; the public-access ones are still there
    assert [x.finding.check_id for x in fixed_by_repair(records, 3)] == ["CKV_AWS_133", "CKV_AWS_21"]


def test_uses_the_last_attempt_the_finding_was_seen_in():
    f = finding("CKV_AWS_21")
    p = patch("/buckets/0/versioning", False, True, "CKV_AWS_21")
    out = fixed_by_repair([rec(1, [f], [p]), rec(2, [f], [p]), rec(3, [])], 3)
    assert [(x.last_seen_attempt, x.fixed_in_attempt, x.patch.attempt) for x in out] == [(2, 3, 2)]


def test_an_unvalidated_target_fixes_nothing():
    a1 = rec(1, [finding("CKV_AWS_21")], [patch("/buckets/0/versioning", False, True, "CKV_AWS_21")])
    assert fixed_by_repair([a1, rec(2, [], validated=False)], 2) == []
    assert no_longer_reported([a1, rec(2, [], validated=False)], 2) == []
    assert fixed_by_repair([a1], 7) == []  # no such attempt


def test_gone_without_a_matching_patch_is_no_longer_reported_never_fixed():
    a1 = rec(1, [finding("CKV_NEW_1", cls=C.LLM_FIX)],
             [patch("/buckets/0/versioning", False, True, "CKV_AWS_21")])
    assert fixed_by_repair([a1, rec(2, [])], 2) == []
    [gone] = no_longer_reported([a1, rec(2, [])], 2)
    assert (gone.finding.check_id, gone.last_seen_attempt, gone.gone_in_attempt) == ("CKV_NEW_1", 1, 2)


def test_a_rejected_patch_is_never_linked_as_a_fix():
    # the refused (locked) patch is on exactly this finding's path; an applied one is on another path
    a1 = rec(1, [finding("CKV_AWS_21")], [
        patch("/buckets/0/versioning", False, True, "CKV_AWS_21", applied=False),
        patch("/databases/0/backup_days", 0, 7, "CKV_AWS_133"),
    ])
    assert fixed_by_repair([a1, rec(2, [])], 2) == []
    assert [g.finding.check_id for g in no_longer_reported([a1, rec(2, [])], 2)] == ["CKV_AWS_21"]
    assert [p.path for p in applied_patches([a1])] == ["/databases/0/backup_days"]


# --- scan_completed: what "validated" means ---------------------------------------

def step(name, code=0, stdout="", timed_out=False) -> StepResult:
    return StepResult(name=name, exit_code=code, timed_out=timed_out, duration_ms=1, stdout=stdout, stderr="")


CHECKOV_CLEAN = json.dumps({"results": {"failed_checks": []},
                            "summary": {"passed": 1, "failed": 0, "parsing_errors": 0}})


def result(*steps: StepResult) -> dict:
    return SandboxResult(schema_version=1, steps=list(steps)).model_dump(mode="json", by_alias=True)


def complete(checkov: StepResult | None = None) -> dict:
    return result(step("fmt"), step("init"), step("validate"), checkov or step("checkov", 0, CHECKOV_CLEAN))


def test_a_completed_scan_is_validated():
    assert scan_completed(complete()) is True
    assert scan_completed(complete(step("checkov", 1, checkov_report(("CKV_AWS_21", BUCKET))))) is True


@pytest.mark.parametrize("tool_results", [
    None,  # never ran
    result(step("fmt"), step("init"), step("validate", 1)),  # validate failed, Checkov never ran
    result(step("fmt"), step("init", 1)),  # init failed
    result(step("fmt", 3), step("init"), step("validate"), step("checkov", 0, CHECKOV_CLEAN)),  # fmt failed
    complete(step("checkov", 2, "Traceback (most recent call last): ...")),  # Checkov crashed
    complete(step("checkov", 0, "", timed_out=True)),  # Checkov timed out
    complete(step("checkov", 1, "not json")),  # unreadable report
    # counts readable, but the failed list disagrees with the summary: the worker fails this
    complete(step("checkov", 1, json.dumps({"results": {"failed_checks": []},
                                            "summary": {"passed": 0, "failed": 2, "parsing_errors": 0}}))),
    {"schema_version": 1, "steps": "garbage"},  # not a SandboxResult
], ids=["none", "validate-failed", "init-failed", "fmt-failed", "checkov-crashed", "checkov-timeout",
        "checkov-unreadable", "checkov-count-mismatch", "malformed"])
def test_an_incomplete_scan_is_not_validated(tool_results):
    assert scan_completed(tool_results) is False


def test_patch_path_for_unknown_check_or_component_is_none():
    s = InfraSpec.model_validate(spec_data())
    assert patch_path(s, finding("CKV_AWS_21")) == "/buckets/0/versioning"
    assert patch_path(s, finding("CKV_NEW_1")) is None
    assert patch_path(s, finding("CKV_AWS_21", resource="aws_s3_bucket.other")) is None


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
