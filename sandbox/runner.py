"""Fixed entrypoint of the sandbox container.

Runs a hard-coded tool sequence over /work and writes /work/result.json.
Takes no arguments and reads no environment: nothing from a user or an LLM
can change what is executed.
"""
from __future__ import annotations

import json
import subprocess
import time

WORK = "/work"
STEP_TIMEOUT_S = 60

# (name, argv, stop_if_failed)
STEPS: list[tuple[str, list[str], bool]] = [
    ("fmt", ["terraform", "fmt", "-check", "-diff", "-no-color"], False),
    ("init", ["terraform", "init", "-backend=false", "-input=false", "-no-color"], True),
    ("validate", ["terraform", "validate", "-json"], True),
    (
        "checkov",
        [
            "checkov", "-d", ".", "--framework", "terraform", "--output", "json", "--quiet", "--compact",
            # Offline: no Prisma Cloud downloads, no external module fetches.
            "--skip-download", "--download-external-modules", "false",
        ],
        False,
    ),
]

MAX_OUTPUT = 2_000_000  # bytes per stream, so a tool cannot flood the result


def run_step(name: str, argv: list[str]) -> dict:
    started = time.monotonic()
    try:
        proc = subprocess.run(  # noqa: S603 - argv list, no shell
            argv, cwd=WORK, capture_output=True, timeout=STEP_TIMEOUT_S, check=False
        )
        code, out, err, timed_out = proc.returncode, proc.stdout, proc.stderr, False
    except subprocess.TimeoutExpired as exc:
        code, out, err, timed_out = -1, exc.stdout or b"", exc.stderr or b"", True
    except FileNotFoundError:
        code, out, err, timed_out = -2, b"", f"{argv[0]} not installed".encode(), False
    return {
        "name": name,
        "exit_code": code,
        "timed_out": timed_out,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "stdout": out[:MAX_OUTPUT].decode("utf-8", "replace"),
        "stderr": err[:MAX_OUTPUT].decode("utf-8", "replace"),
    }


def main() -> None:
    results = []
    for name, argv, stop_if_failed in STEPS:
        step = run_step(name, argv)
        results.append(step)
        # checkov exits 1 when it finds failed checks; that is data, not a crash.
        if stop_if_failed and step["exit_code"] != 0:
            break
    with open(f"{WORK}/result.json", "w", encoding="utf-8") as fh:
        json.dump({"schema": 1, "steps": results}, fh)


if __name__ == "__main__":
    main()
