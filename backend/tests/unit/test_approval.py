"""The approval gate (app.runs.approval): pure, no database."""
from __future__ import annotations

import pytest

from app.findings.models import Finding, FindingClass
from app.runs.approval import Acceptance, FindingRef, blockers, check_approval, describe

C = FindingClass


def finding(check_id, cls, resource="aws_s3_bucket.a", severity="medium") -> Finding:
    return Finding(tool="checkov", check_id=check_id, resource=resource, severity=severity,
                   message=f"msg {check_id}", finding_class=cls)


def ref(check_id, resource="aws_s3_bucket.a") -> FindingRef:
    return FindingRef(check_id=check_id, resource=resource)


BASELINE = finding("CKV_BASE", C.ACCEPTED_BASELINE)


@pytest.mark.parametrize("cls,severity", [
    (C.NEEDS_USER, "low"), (C.AUTO_FIX, "medium"), (C.LLM_FIX, "high"), (C.INTERNAL, "high"),
])
def test_every_open_class_blocks_whatever_its_severity(cls, severity):
    f = finding("CKV_X", cls, severity=severity)
    result = check_approval([f, BASELINE], [])
    assert not result.ok and result.missing == [ref("CKV_X")]
    # failing input for the above: accepting it passes, and the baseline needs nothing
    ok = check_approval([f, BASELINE], [Acceptance("CKV_X", "aws_s3_bucket.a", "  known risk  ")])
    assert ok.ok and [a.reason for a in ok.accepted] == ["known risk"]


def test_only_baseline_is_not_a_blocker():
    assert blockers([BASELINE]) == []
    assert check_approval([BASELINE], []).ok


@pytest.mark.parametrize("reason", ["", "   ", "\n\t"])
def test_a_blank_reason_does_not_accept(reason):
    acceptance = Acceptance("CKV_X", "aws_s3_bucket.a", reason)
    result = check_approval([finding("CKV_X", C.NEEDS_USER)], [acceptance])
    assert not result.ok and result.blank == [ref("CKV_X")] and result.missing == []
    assert result.accepted == []


def test_an_acceptance_for_nothing_open_is_rejected():
    result = check_approval([BASELINE], [Acceptance("CKV_BASE", "aws_s3_bucket.a", "x"),
                                         Acceptance("CKV_GONE", "aws_s3_bucket.a", "x")])
    # a baseline finding is not open, so accepting it is as wrong as accepting a missing one
    assert result.unmatched == [ref("CKV_BASE"), ref("CKV_GONE")]


def test_same_check_on_another_resource_does_not_match():
    result = check_approval([finding("CKV_X", C.NEEDS_USER)], [Acceptance("CKV_X", "aws_s3_bucket.b", "x")])
    assert result.unmatched == [ref("CKV_X", "aws_s3_bucket.b")] and result.missing == [ref("CKV_X")]


def test_two_acceptances_for_one_blocker_are_rejected():
    a = Acceptance("CKV_X", "aws_s3_bucket.a", "x")
    result = check_approval([finding("CKV_X", C.NEEDS_USER)], [a, a])
    assert result.duplicate == [ref("CKV_X")] and not result.ok


def test_accepted_snapshot_keeps_the_finding_and_the_reason():
    f = finding("CKV_X", C.LLM_FIX, severity="high")
    [a] = check_approval([f], [Acceptance("CKV_X", "aws_s3_bucket.a", "ok")]).accepted
    assert a.model_dump() == {"tool": "checkov", "check_id": "CKV_X", "resource": "aws_s3_bucket.a",
                              "severity": "high", "message": "msg CKV_X", "reason": "ok"}


def test_describe_counts_every_problem():
    result = check_approval([finding("A", C.NEEDS_USER), finding("B", C.NEEDS_USER)],
                            [Acceptance("B", "aws_s3_bucket.a", " "), Acceptance("Z", "r", "x")])
    assert describe(result) == "2 open findings need a written reason; 1 acceptance matches no open finding"
