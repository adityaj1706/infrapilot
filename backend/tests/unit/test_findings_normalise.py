"""Recorded tool output (tests/fixtures/tools, captured from the sandbox image) to findings."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.findings.models import Finding, FindingClass
from app.findings.normalise import (
    NormaliseError,
    checkov_findings,
    findings_from_result,
    fmt_findings,
    validate_findings,
)
from app.findings.rules import PUBLIC_PROD_LB, RULES, classify, classify_for_spec
from app.sandbox.runner import SandboxResult, StepResult
from app.spec.models import InfraSpec

TOOLS = Path(__file__).parent.parent / "fixtures" / "tools"
C = FindingClass


def fixture(name: str) -> str:
    return (TOOLS / name).read_text(encoding="utf-8")


def failed_check(check_id="CKV_AWS_21", resource="aws_s3_bucket.a", file_path="/storage.tf"):
    return {"check_id": check_id, "resource": resource, "file_path": file_path,
            "check_name": "a check"}


def report(*failed) -> str:
    return json.dumps({"check_type": "terraform", "results": {"failed_checks": list(failed)},
                       "summary": {"passed": 0, "failed": len(failed), "parsing_errors": 0}})


# --- checkov -------------------------------------------------------------------------------


def test_recorded_checkov_report_maps_to_classified_findings():
    findings = checkov_findings(fixture("checkov-site-assets.json"))
    assert len(findings) == 17
    by_key = {(f.check_id, f.resource): f for f in findings}
    public = by_key[("CKV_AWS_54", "aws_s3_bucket_public_access_block.public-www")]
    assert (public.tool, public.finding_class, public.severity) == ("checkov", C.AUTO_FIX, "high")
    assert public.file == "storage.tf"  # Checkov's leading "/" is dropped
    assert public.message == "Ensure S3 bucket has block public policy enabled"
    assert by_key[("CKV_AWS_21", "aws_s3_bucket.public-www")].finding_class == C.AUTO_FIX
    assert by_key[("CKV_AWS_144", "aws_s3_bucket.assets")].finding_class == C.ACCEPTED_BASELINE


@pytest.mark.parametrize("name", ["checkov-site-assets.json", "checkov-shop-data.json"])
def test_every_check_the_current_templates_trigger_has_a_rule(name):
    """A new Checkov check firing on our templates must be classified on purpose."""
    unknown = {f.check_id for f in checkov_findings(fixture(name)) if f.check_id not in RULES}
    assert unknown == set()


def test_unknown_check_is_llm_fix_and_stays_open():
    [f] = checkov_findings(report(failed_check("CKV_AWS_999999")))
    assert (f.finding_class, f.severity) == (C.LLM_FIX, "medium")
    assert classify("CKV_AWS_999999").finding_class == C.LLM_FIX


def test_duplicate_checks_collapse_and_reports_may_be_a_list():
    one = json.loads(report(failed_check(), failed_check()))
    findings = checkov_findings(json.dumps([one, one]))
    assert [f.key for f in findings] == ["checkov:CKV_AWS_21:aws_s3_bucket.a"]


def test_empty_scan_has_no_findings():
    empty = json.dumps({"passed": 0, "failed": 0, "skipped": 0, "parsing_errors": 0,
                        "resource_count": 0, "checkov_version": "3.4.11"})
    assert checkov_findings(empty) == []
    assert checkov_findings(report()) == []


@pytest.mark.parametrize(
    "stdout",
    [
        "not json",
        "[1]",
        # Counts say a check failed but none is listed: never read as clean.
        json.dumps({"summary": {"passed": 3, "failed": 1, "parsing_errors": 0}}),
        json.dumps({"results": {}}),
        json.dumps({"results": {"failed_checks": "x"}}),
        json.dumps({"results": {"failed_checks": ["x"]}}),
        report({"resource": "r", "file_path": "/f.tf", "check_name": "n"}),  # no check_id
        report(failed_check() | {"resource": None}),
        # Summary says 2 failed, the list has none: checks we cannot see.
        json.dumps({"results": {"failed_checks": []},
                    "summary": {"passed": 3, "failed": 2, "parsing_errors": 0}}),
        json.dumps({"results": {"failed_checks": []}}),  # no summary to check the list against
    ],
    ids=["not-json", "not-object", "summary-only", "no-failed-checks", "failed-not-list",
         "entry-not-object", "no-check-id", "bad-resource", "count-mismatch", "no-summary"],
)
def test_malformed_checkov_report_raises(stdout):
    with pytest.raises(NormaliseError):
        checkov_findings(stdout)


# --- terraform validate and fmt --------------------------------------------------------------


def test_recorded_validate_error_is_internal():
    [f] = validate_findings(fixture("validate-error.json"))
    assert (f.tool, f.finding_class, f.severity) == ("terraform_validate", C.INTERNAL, "high")
    assert f.file == "broken.tf"
    assert f.check_id == "Unsupported argument" and "not_an_argument" in f.message


def test_clean_validate_has_no_findings():
    assert validate_findings(fixture("validate-ok.json")) == []


@pytest.mark.parametrize("stdout", ["", "{}", json.dumps({"diagnostics": [{"severity": "fatal"}]}),
                                    json.dumps({"diagnostics": [{"severity": "error"}]})])
def test_malformed_validate_report_raises(stdout):
    with pytest.raises(NormaliseError):
        validate_findings(stdout)


def test_recorded_fmt_diff_names_the_file():
    [f] = fmt_findings(fixture("fmt-diff.txt"), 3)
    assert (f.tool, f.finding_class, f.file) == ("terraform_fmt", C.INTERNAL, "broken.tf")
    assert fmt_findings(fixture("fmt-diff.txt"), 0) == []
    # A failure without a diff still counts, with no file.
    assert [f.file for f in fmt_findings("", 3)] == [""]


# --- whole sandbox result ----------------------------------------------------------------------


def step(name, code=0, stdout="", timed_out=False):
    return StepResult(name=name, exit_code=code, timed_out=timed_out, duration_ms=1, stdout=stdout, stderr="")


def test_result_reads_only_steps_that_ran_to_completion():
    result = SandboxResult(schema_version=1, steps=[
        step("fmt", 3, fixture("fmt-diff.txt")), step("init", 1)])  # init failed: nothing else ran
    assert [f.tool for f in findings_from_result(result)] == ["terraform_fmt"]

    crashed = SandboxResult(schema_version=1, steps=[
        step("fmt"), step("init"), step("validate", 0, fixture("validate-ok.json")),
        step("checkov", 2, "Traceback ...")])  # crashed scan: reported by outcome.failure, not read
    assert findings_from_result(crashed) == []

    full = SandboxResult(schema_version=1, steps=[
        step("fmt"), step("init"), step("validate", 0, fixture("validate-ok.json")),
        step("checkov", 1, fixture("checkov-site-assets.json"))])
    assert len(findings_from_result(full)) == 17


def test_every_rule_documents_its_reason():
    assert all(rule.reason for rule in RULES.values())
    assert {r.finding_class for r in RULES.values()} >= {C.AUTO_FIX, C.NEEDS_USER, C.ACCEPTED_BASELINE}


# --- environment-aware classification (public prod load balancers) ------------

def _lb_finding(check_id: str, resource: str = "aws_lb.web"):
    rule = RULES[check_id]
    return Finding(tool="checkov", check_id=check_id, severity=rule.severity, resource=resource,
                   finding_class=rule.finding_class)


def _service_spec(environment: str, public: bool = True):
    return InfraSpec.model_validate({"name": "shop", "environment": environment,
                                     "network": {"nat_gateway": "single"},
                                     "services": [{"name": "web", "public": public}]})


def test_public_prod_load_balancer_turns_waf_and_access_logs_into_decisions():
    findings = [_lb_finding("CKV2_AWS_28"), _lb_finding("CKV_AWS_91"), _lb_finding("CKV_AWS_150")]
    out = classify_for_spec(_service_spec("prod"), findings)
    assert [(f.check_id, f.finding_class.value, f.severity) for f in out] == [
        ("CKV2_AWS_28", "needs_user", "medium"),
        ("CKV_AWS_91", "needs_user", "medium"),
        ("CKV_AWS_150", "accepted_baseline", "low"),  # not in the list: unchanged
    ]
    # The default (no spec context) stays the documented baseline.
    assert all(RULES[c].finding_class.value == "accepted_baseline" for c in PUBLIC_PROD_LB)


@pytest.mark.parametrize(("environment", "public", "resource"), [
    ("staging", True, "aws_lb.web"),     # not production
    ("prod", False, "aws_lb.web"),       # internal load balancer
    ("prod", True, "aws_lb.other"),      # not this spec's public service
])
def test_waf_stays_baseline_outside_public_prod(environment, public, resource):
    out = classify_for_spec(_service_spec(environment, public), [_lb_finding("CKV2_AWS_28", resource)])
    assert out[0].finding_class.value == "accepted_baseline"
