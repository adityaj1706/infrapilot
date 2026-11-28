"""Command line entry point: spec file in, rendered and validated Terraform out.

Thin by design: it parses arguments, calls the existing loader, renderer and
sandbox runner, and prints what happened. It never deletes anything.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import docker.errors
import requests
from pydantic import ValidationError

from app.sandbox.runner import SandboxError, SandboxResult, run_sandbox
from app.spec.models import InfraSpec
from app.terraform.renderer import render

# Blueprint sandbox timeout for the whole container run.
SANDBOX_TIMEOUT_S = 120

EXIT_OK = 0
EXIT_VALIDATION_FAILED = 1
EXIT_BAD_INPUT = 2
EXIT_SANDBOX = 3
EXIT_INTERRUPTED = 130

REQUIRED_STEPS = ("fmt", "init", "validate")
LISTED_ENTRIES = 5

EXIT_CODES_HELP = """\
exit codes:
  0    fmt, init and validate passed and the Checkov scan completed
       (failed Checkov checks are printed as a warning)
  1    fmt, init or validate failed
  2    bad input: invalid spec, unsupported component, --out not new/empty
  3    sandbox problem: SandboxError, Docker unavailable, timeout, out of
       memory, or the Checkov scan did not complete
  130  interrupted with Ctrl+C

Output files are kept on every exit code except when the spec is invalid or
unsupported, or --out is refused; on 1 and 3 they are kept for inspection.
"""


class BadInput(Exception):
    """Exit 2: the user's input cannot be processed."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="Render an InfraSpec to Terraform and validate it in the sandbox.",
        epilog=EXIT_CODES_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser(
        "generate",
        help="render a spec and validate it",
        description="Render SPEC into --out, then run fmt, init, validate and Checkov in the sandbox.",
        epilog=EXIT_CODES_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    gen.add_argument("spec", type=Path, metavar="SPEC", help="path to an InfraSpec JSON file")
    gen.add_argument(
        "--out", type=Path, required=True, metavar="DIR", help="output directory (must be new or empty)"
    )
    return parser


def load_spec(path: Path) -> InfraSpec:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BadInput(f"cannot read spec file {path}: {exc}") from exc
    try:
        return InfraSpec.model_validate_json(text)
    except ValidationError as exc:
        # Field path and message only: input values are never echoed.
        lines = [f"invalid spec {path} ({exc.error_count()} error(s)):"]
        for err in exc.errors(include_url=False, include_input=False):
            loc = ".".join(str(p) for p in err["loc"]) or "(spec)"
            lines.append(f"  {loc}: {err['msg']}")
        raise BadInput("\n".join(lines)) from exc


def _os_error(exc: OSError, path: Path) -> str:
    """Path and reason, without a traceback."""
    return f"cannot write {exc.filename or path}: {exc.strerror or exc}"


def check_out_dir(out: Path) -> None:
    if not out.exists():
        return
    if not out.is_dir():
        raise BadInput(f"--out {out} is a file, not a directory; choose a new or empty directory")
    entries = sorted(p.name for p in out.iterdir())
    if entries:
        shown = ", ".join(entries[:LISTED_ENTRIES])
        more = f" and {len(entries) - LISTED_ENTRIES} more" if len(entries) > LISTED_ENTRIES else ""
        raise BadInput(
            f"--out {out} is a non-empty directory (contains {shown}{more}); "
            "choose a new or empty directory"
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


def summarise(result: SandboxResult) -> int:
    """Print one line per step and return the exit code for this result."""
    steps = {s.name: s for s in result.steps}
    for s in result.steps:
        if s.timed_out:
            status = "TIMEOUT"
        elif s.name == "checkov":
            status = "done" if s.exit_code in (0, 1) else f"FAIL (exit {s.exit_code})"
        else:
            status = "pass" if s.exit_code == 0 else f"FAIL (exit {s.exit_code})"
        print(f"  {s.name:<9} {status:<16} {s.duration_ms / 1000:6.1f}s")

    if result.timed_out:
        print(f"error: sandbox run exceeded {SANDBOX_TIMEOUT_S}s and was killed", file=sys.stderr)
        return EXIT_SANDBOX
    if result.oom_killed:
        print("error: a sandbox process ran out of memory", file=sys.stderr)
        return EXIT_SANDBOX
    if any(steps[n].timed_out for n in REQUIRED_STEPS if n in steps):
        print("error: a Terraform step timed out in the sandbox", file=sys.stderr)
        return EXIT_SANDBOX
    failed = [n for n in REQUIRED_STEPS if n not in steps or steps[n].exit_code != 0]
    if failed:
        print(f"Terraform validation FAILED: {', '.join(failed)} (details in result.json)")
        return EXIT_VALIDATION_FAILED

    checkov = steps.get("checkov")
    counts = None
    if checkov and not checkov.timed_out and checkov.exit_code in (0, 1):
        counts = checkov_counts(checkov.stdout)
    if counts is None:
        print(
            "error: Terraform validation passed, but the Checkov security scan did not complete "
            "(details in result.json)",
            file=sys.stderr,
        )
        return EXIT_SANDBOX
    passed, failed_checks = counts
    print(f"Checkov: {passed} passed, {failed_checks} failed")
    if failed_checks:
        print(f"warning: {failed_checks} Checkov check(s) failed; they do not fail the run yet")
    return EXIT_OK


def generate(spec_path: Path, out: Path) -> int:
    spec = load_spec(spec_path)
    try:
        files = render(spec)  # before touching the disk
    except NotImplementedError as exc:
        raise BadInput(f"unsupported component in {spec_path}: {exc}") from exc
    try:
        check_out_dir(out)
        out.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (out / name).write_text(content, encoding="utf-8")
    except OSError as exc:
        raise BadInput(_os_error(exc, out)) from exc
    print(f"Rendered {len(files)} files: {', '.join(files)}")

    print(f"Running sandbox (timeout {SANDBOX_TIMEOUT_S}s)...")
    try:
        result = run_sandbox(files, SANDBOX_TIMEOUT_S)
    except SandboxError as exc:
        print(f"error: sandbox failed: {exc}", file=sys.stderr)
        return EXIT_SANDBOX
    except (docker.errors.DockerException, requests.exceptions.RequestException) as exc:
        print(f"error: Docker unavailable or failed: {exc}", file=sys.stderr)
        return EXIT_SANDBOX
    try:
        (out / "result.json").write_text(result.model_dump_json(by_alias=True, indent=2), encoding="utf-8")
    except OSError as exc:
        raise BadInput(_os_error(exc, out / "result.json")) from exc

    code = summarise(result)
    print(f"Output: {out.resolve()}")
    return code


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return generate(args.spec, args.out)
    except BadInput as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_BAD_INPUT
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    raise SystemExit(main())
