"""Fixed entrypoint of the sandbox container.

Runs a hard-coded tool sequence over /work and writes /work/result.json.
Takes no arguments and reads no environment: nothing from a user or an LLM
can change what is executed.
"""
from __future__ import annotations

import contextlib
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


def _kill_group(pgid: int) -> None:
    # The group may already be empty (everything exited, leader reaped).
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGKILL)


def _kill_leftovers(pgid: int) -> None:
    """Kill everything a finished step left running, before the next step.

    Outside the container (unit tests) only the step's process group is
    killed. Inside it this runner is PID 1, so every other process is a
    leftover: kill them all, including any that left the group via setsid(),
    then reap them, since orphans are re-parented to PID 1.
    """
    _kill_group(pgid)
    if os.getpid() != 1:
        return
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        others = [int(e) for e in os.listdir("/proc") if e.isdigit() and int(e) != 1]
        for pid in others:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        with contextlib.suppress(ChildProcessError):
            while os.waitpid(-1, os.WNOHANG)[0] > 0:
                pass
        if not others:
            return
        time.sleep(0.01)


def run_step(name: str, argv: list[str], timeout_s: float = STEP_TIMEOUT_S) -> dict:
    started = time.monotonic()
    out, err = bytearray(), bytearray()
    note = ""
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
            _kill_group(proc.pid)
            code, timed_out = proc.wait(), True
        # Also after a normal exit: a child may still be running and holding
        # the pipes. Killing it closes them, so the readers reach EOF.
        _kill_leftovers(proc.pid)
        for r in readers:
            r.join(timeout=5)
        if any(r.is_alive() for r in readers):  # only possible outside PID 1
            note = "\n[runner: a process outlived cleanup; output may be incomplete]"
    return {
        "name": name,
        "exit_code": -1 if timed_out else code,
        "timed_out": timed_out,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "stdout": bounded_text(bytes(out)),
        "stderr": bounded_text(bytes(err) + note.encode()),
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
