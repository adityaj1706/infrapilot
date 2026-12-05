"""Read a SandboxResult: did Terraform pass, did the Checkov scan complete.

Shared by the CLI (which prints) and the worker (which records an error).
"""
from __future__ import annotations

import json

from app.sandbox.runner import (
    CONTAINER_TMP,
    MIB,
    TMP_TMPFS_BYTES,
    WORK_TMPFS_BYTES,
    WORKDIR,
    SandboxResult,
)

REQUIRED_STEPS = ("fmt", "init", "validate")
DISK_FULL_MESSAGE = (
    f"the sandbox ran out of writable space ({WORKDIR} {WORK_TMPFS_BYTES // MIB} MiB, "
    f"{CONTAINER_TMP} {TMP_TMPFS_BYTES // MIB} MiB) and stopped"
)


def checkov_counts(stdout: str) -> tuple[int, int] | None:
    """(passed, failed) from Checkov's JSON report, or None if unreadable or partial.

    A scan with resources nests the counts under "summary"; an empty scan
    puts them at the top level. Parsing errors mean some files were skipped.
    """
    try:
        report = json.loads(stdout)
    except ValueError:
        return None
    if not isinstance(report, dict):
        return None
    summary = report.get("summary", report)
    if not isinstance(summary, dict):
        return None
    counts = [summary.get(k) for k in ("passed", "failed", "parsing_errors")]
    if not all(isinstance(c, int) and not isinstance(c, bool) and c >= 0 for c in counts):
        return None
    passed, failed, parsing_errors = counts
    if parsing_errors:
        return None
    return passed, failed


def failure(result: SandboxResult) -> tuple[str, str] | None:
    """(error class, message) if the result means the run cannot go on, else None.

    Checkov findings are not a failure (yet); a Checkov scan that did not
    complete is, because "no findings" could then be wrong.
    """
    steps = {s.name: s for s in result.steps}
    if result.timed_out:
        return "sandbox_timeout", "sandbox run exceeded its timeout and was killed"
    if result.oom_killed:
        return "sandbox_oom", "a sandbox process ran out of memory"
    if result.disk_full:
        return "sandbox_disk_full", DISK_FULL_MESSAGE
    if "unpack" in steps:
        return "sandbox_error", f"the sandbox could not write the input files: {steps['unpack'].stderr}"
    timed_out = [n for n in REQUIRED_STEPS if n in steps and steps[n].timed_out]
    if timed_out:
        return "sandbox_timeout", f"Terraform step timed out: {', '.join(timed_out)}"
    failed = [n for n in REQUIRED_STEPS if n not in steps or steps[n].exit_code != 0]
    if failed:
        # Template output that does not format, init or validate is our bug (blueprint
        # class "internal"), never something to repair.
        return "internal", f"Terraform validation failed: {', '.join(failed)}"
    checkov = steps.get("checkov")
    if not checkov or checkov.timed_out or checkov.exit_code not in (0, 1) or (
        checkov_counts(checkov.stdout) is None
    ):
        return "sandbox_error", "the Checkov security scan did not complete"
    return None
