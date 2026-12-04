"""Tool output to `Finding`: the only place that reads raw tool reports.

Each function takes what the sandbox recorded for one step and returns
findings, or raises NormaliseError when the report is not what the tool
produces. A report we cannot read is never taken as "no findings".
"""
from __future__ import annotations

import json
import re
from typing import Any

from app.findings.models import Finding, FindingClass
from app.findings.rules import classify, decision_for
from app.sandbox.runner import SandboxResult

INTERNAL_REASON = "the generated Terraform is wrong: a template bug, never repaired"


class NormaliseError(ValueError):
    """A tool report could not be read."""


def _load(stdout: str, tool: str) -> Any:
    try:
        return json.loads(stdout)
    except ValueError as exc:
        raise NormaliseError(f"{tool} output is not JSON") from exc


def _str(entry: dict[str, Any], key: str, tool: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str):
        raise NormaliseError(f"{tool} entry has no string {key!r}")
    return value


def _unique(findings: list[Finding]) -> list[Finding]:
    seen: dict[str, Finding] = {}
    for f in findings:
        seen.setdefault(f.key, f)
    return list(seen.values())


def checkov_findings(stdout: str) -> list[Finding]:
    """Failed checks from Checkov's JSON report (`--output json`).

    One framework gives a single report object; several give a list. A scan
    with no resources has no "results" key and nothing failed.
    """
    report = _load(stdout, "checkov")
    reports = report if isinstance(report, list) else [report]
    findings: list[Finding] = []
    for rep in reports:
        if not isinstance(rep, dict):
            raise NormaliseError("checkov report is not an object")
        if "results" not in rep:
            if rep.get("failed") == 0:
                continue  # empty scan: counts at the top level, no results
            raise NormaliseError("checkov report has no results")
        failed = rep["results"].get("failed_checks") if isinstance(rep["results"], dict) else None
        if not isinstance(failed, list):
            raise NormaliseError("checkov report has no failed_checks list")
        summary = rep.get("summary")
        if not isinstance(summary, dict) or summary.get("failed") != len(failed):
            # Counts that disagree with the list mean checks we cannot see.
            raise NormaliseError("checkov failed_checks do not match the summary count")
        for entry in failed:
            if not isinstance(entry, dict):
                raise NormaliseError("checkov failed check is not an object")
            check_id = _str(entry, "check_id", "checkov")
            rule = classify(check_id)
            findings.append(Finding(
                tool="checkov",
                check_id=check_id,
                severity=rule.severity,
                resource=_str(entry, "resource", "checkov"),
                file=_str(entry, "file_path", "checkov").lstrip("/"),
                message=_str(entry, "check_name", "checkov"),
                finding_class=rule.finding_class,
                reason=rule.reason,
                decision=decision_for(rule),
            ))
    return _unique(findings)


def validate_findings(stdout: str) -> list[Finding]:
    """Diagnostics from `terraform validate -json`. All are `internal`:
    template output that does not validate is our bug, never repaired."""
    report = _load(stdout, "terraform validate")
    diagnostics = report.get("diagnostics") if isinstance(report, dict) else None
    if not isinstance(diagnostics, list):
        raise NormaliseError("terraform validate report has no diagnostics list")
    findings = []
    for d in diagnostics:
        if not isinstance(d, dict) or d.get("severity") not in ("error", "warning"):
            raise NormaliseError("terraform validate diagnostic has no known severity")
        summary = _str(d, "summary", "terraform validate")
        detail = d.get("detail") if isinstance(d.get("detail"), str) else ""
        rng = d.get("range") if isinstance(d.get("range"), dict) else {}
        filename = rng.get("filename") if isinstance(rng.get("filename"), str) else ""
        findings.append(Finding(
            tool="terraform_validate",
            check_id=summary,
            severity="high" if d["severity"] == "error" else "low",
            resource=filename,
            file=filename,
            message=f"{summary}: {detail}" if detail else summary,
            finding_class=FindingClass.INTERNAL,
            reason=INTERNAL_REASON,
        ))
    return _unique(findings)


_FMT_FILE = re.compile(r"^--- old/(\S+)$", re.MULTILINE)


def fmt_findings(stdout: str, exit_code: int) -> list[Finding]:
    """One `internal` finding per file `terraform fmt -check -diff` would change."""
    if exit_code == 0:
        return []
    files = _FMT_FILE.findall(stdout) or [""]
    return [
        Finding(tool="terraform_fmt", check_id="fmt", severity="low", resource=f, file=f,
                message="file is not in canonical format", finding_class=FindingClass.INTERNAL,
                reason=INTERNAL_REASON)
        for f in dict.fromkeys(files)
    ]


def findings_from_result(result: SandboxResult) -> list[Finding]:
    """Findings from every step that ran and produced a report.

    A step that did not run (an earlier one stopped the sequence) or timed
    out has nothing to read; `sandbox.outcome.failure` reports those.
    """
    steps = {s.name: s for s in result.steps}
    findings: list[Finding] = []
    if (fmt := steps.get("fmt")) and not fmt.timed_out:
        findings += fmt_findings(fmt.stdout, fmt.exit_code)
    if (validate := steps.get("validate")) and not validate.timed_out and validate.stdout.strip():
        findings += validate_findings(validate.stdout)
    if (checkov := steps.get("checkov")) and not checkov.timed_out and checkov.exit_code in (0, 1):
        findings += checkov_findings(checkov.stdout)
    return findings
