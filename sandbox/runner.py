"""Fixed entrypoint of the sandbox container.

Reads a tar of flat *.tf files on stdin, writes them into /work, runs a
hard-coded tool sequence over them and prints one JSON result on stdout
(logs go to stderr). The root filesystem is read-only; /work and /tmp are
size-limited tmpfs mounts. Takes no arguments and reads no environment:
nothing from a user or an LLM can change what is executed.
"""
from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time

WORK = "/work"
STEP_TIMEOUT_S = 60

# The writable tmpfs mounts. Less free space than this after a step means
# the area filled up: a write that failed with ENOSPC left at most one chunk.
WRITABLE = (WORK, "/tmp")  # noqa: S108 - a tmpfs inside the container
MIN_FREE_BYTES = 1024 * 1024
# Same rule as the host's FILE_NAME: flat names, so nothing lands outside /work.
TF_NAME = re.compile(r"^[A-Za-z0-9_-]+\.tf$")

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
# so the result stays under 4 steps x 2 streams x 2 MB = 16 MB, below the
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


class UnpackError(Exception):
    """The input archive held something other than flat *.tf regular files."""


def unpack(stream, dest: str | None = None) -> None:
    """Write each member of a streamed tar into `dest`, refusing anything unexpected.

    Members are copied by hand rather than extracted, so no link, device,
    directory or path from the archive is ever created. OSError (ENOSPC when
    the tmpfs is full, EFBIG over the file size limit) propagates.
    """
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            if not member.isreg() or not TF_NAME.fullmatch(member.name):
                raise UnpackError(f"unexpected archive member {member.name!r}")
            src = tar.extractfile(member)
            # "x": a repeated name fails instead of overwriting.
            with open(os.path.join(dest or WORK, member.name), "xb") as fh:
                shutil.copyfileobj(src, fh, CHUNK)


def drain(stream) -> None:
    """Read the rest of stdin and drop it.

    Needed after a failed unpack: if the container exits with input still
    unread, Docker's stdin copy blocks and the host never sees the output end.
    The host bounds that case anyway; this keeps the normal failure clean.
    """
    while stream.read(CHUNK):
        pass


def full_areas() -> list[str]:
    """Writable mounts with less than MIN_FREE_BYTES left."""
    full = []
    for path in WRITABLE:
        st = os.statvfs(path)
        if st.f_bavail * st.f_frsize < MIN_FREE_BYTES:
            full.append(path)
    return full


def failed_step(name: str, message: str, started: float) -> dict:
    return {
        "name": name, "exit_code": 1, "timed_out": False,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "stdout": "", "stderr": bounded_text(message.encode()),
    }


def emit(steps: list[dict], disk_full: bool, out=None) -> None:
    """Print the one result on stdout. A partial write (killed mid-way) is invalid JSON."""
    out = out or sys.stdout.buffer
    out.write(json.dumps({"schema": 1, "steps": steps, "disk_full": disk_full}).encode())
    out.flush()


def run_all(stdin) -> tuple[list[dict], bool]:
    started = time.monotonic()
    try:
        try:
            unpack(stdin)
        finally:
            drain(stdin)
    except OSError as exc:
        return [failed_step("unpack", f"writing the input files failed: {exc}", started)], (
            exc.errno == errno.ENOSPC or bool(full_areas()))
    except (tarfile.TarError, UnpackError) as exc:
        return [failed_step("unpack", f"input archive rejected: {exc}", started)], False
    if full_areas():
        return [failed_step("unpack", "the input files filled the work area", started)], True
    results = []
    for name, argv, stop_if_failed in STEPS:
        step = run_step(name, argv)
        results.append(step)
        # A tool that filled a writable area: whatever it reported is unreliable.
        if full_areas():
            return results, True
        # checkov exits 1 when it finds failed checks; that is data, not a crash.
        if stop_if_failed and step["exit_code"] != 0:
            break
    return results, False


def main() -> None:
    emit(*run_all(sys.stdin.buffer))


if __name__ == "__main__":
    main()
