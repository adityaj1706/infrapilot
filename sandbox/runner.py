"""Fixed entrypoint of the sandbox container.

Runs a hard-coded tool sequence over /work and writes /work/result.json.
Takes no arguments and reads no environment: nothing from a user or an LLM
can change what is executed.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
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

# Per stream, measured as JSON-encoded size (escaping can grow a byte to 6),
# so result.json stays under 4 steps x 2 streams x 2 MB = 16 MB, below the
# host's 20 MB limit. Bytes past the cap are read and discarded while the
# tool runs, never held in memory.
MAX_OUTPUT = 2_000_000
CHUNK = 65_536


def _drain(stream, buf: bytearray, limit: int) -> None:
    """Keep the first `limit` bytes of a pipe; read and drop the rest."""
    while chunk := stream.read(CHUNK):
        room = limit - len(buf)
        if room > 0:
            buf += chunk[:room]
    stream.close()


def bounded_text(raw: bytes, limit: int = MAX_OUTPUT) -> str:
    """Decode `raw`, truncated so that json.dumps(result) is at most `limit` bytes."""
    text = raw.decode("utf-8", "replace")
    if len(json.dumps(text)) <= limit:
        return text
    lo, hi = 0, len(text)  # largest prefix whose encoding fits
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(json.dumps(text[:mid])) <= limit:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo]


def run_step(name: str, argv: list[str], timeout_s: float = STEP_TIMEOUT_S) -> dict:
    started = time.monotonic()
    out, err = bytearray(), bytearray()
    try:
        # Own process group, so a timeout kills the tool and every child it
        # spawned (e.g. the provider plugin), which also closes the pipes.
        proc = subprocess.Popen(  # noqa: S603 - argv list, no shell
            argv, cwd=WORK, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True
        )
    except FileNotFoundError:
        code, timed_out, err = -2, False, bytearray(f"{argv[0]} not installed".encode())
    else:
        readers = [
            threading.Thread(target=_drain, args=(proc.stdout, out, MAX_OUTPUT), daemon=True),
            threading.Thread(target=_drain, args=(proc.stderr, err, MAX_OUTPUT), daemon=True),
        ]
        for r in readers:
            r.start()
        try:
            code, timed_out = proc.wait(timeout=timeout_s), False
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            code, timed_out = proc.wait(), True
        for r in readers:
            r.join(timeout=5)  # a detached grandchild could hold a pipe open
    return {
        "name": name,
        "exit_code": -1 if timed_out else code,
        "timed_out": timed_out,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "stdout": bounded_text(bytes(out)),
        "stderr": bounded_text(bytes(err)),
    }


def write_result(steps: list[dict]) -> None:
    # Write then rename: the host sees a complete result.json or none at all.
    tmp = f"{WORK}/.result.json.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"schema": 1, "steps": steps}, fh)
    os.replace(tmp, f"{WORK}/result.json")


def main() -> None:
    results = []
    for name, argv, stop_if_failed in STEPS:
        step = run_step(name, argv)
        results.append(step)
        # checkov exits 1 when it finds failed checks; that is data, not a crash.
        if stop_if_failed and step["exit_code"] != 0:
            break
    write_result(results)


if __name__ == "__main__":
    main()
