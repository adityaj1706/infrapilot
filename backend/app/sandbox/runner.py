"""Host side of the sandbox: run the sandbox image over a set of .tf files.

The container runs the image's fixed entrypoint (sandbox/runner.py) and
nothing else: this module never passes a command (CLAUDE.md invariant 5).
The root filesystem is read-only and the only writable places are sized
tmpfs mounts (invariant 6). The Docker archive API cannot write into those
(it refuses any copy into a read-only container, and does not see tmpfs
contents), so files go in as a tar on the container's stdin and the result
comes out on its stdout, over one Docker attach socket. No host path is used.
"""
from __future__ import annotations

import io
import json
import logging
import posixpath
import re
import socket
import struct
import tarfile
import threading
import uuid
from time import monotonic
from typing import Literal

import docker
import docker.errors
import requests
from docker.models.containers import Container
from docker.types import LogConfig, Ulimit
from pydantic import BaseModel, ConfigDict, Field, ValidationError

log = logging.getLogger(__name__)

SANDBOX_IMAGE = "infrapilot-sandbox:dev"
SANDBOX_UID = 10001
WORKDIR = "/work"
CONTAINER_TMP = "/tmp"  # noqa: S108 - a tmpfs inside the container, not a host path

# Blueprint sandbox timeout for the whole container run.
SANDBOX_TIMEOUT_S = 120

# Labels on every sandbox container, so a leftover one can be traced to its run.
LABEL_SANDBOX = "infrapilot.sandbox"
LABEL_RUN_ID = "infrapilot.run_id"

MIB = 1024 * 1024

# The only writable places (the root filesystem is read-only). Measured on the
# two-services fixture: /work holds ~30 KB (inputs, the .terraform symlink tree,
# the lock file); /tmp ~250 KB (Checkov's lark grammar cache); nothing writes
# /dev/shm. HOME needs nothing (Rosetta skips its cache when HOME is read-only).
# noexec is safe: the provider runs from /opt/mirror through a symlink.
WORK_TMPFS_BYTES = 32 * MIB
TMP_TMPFS_BYTES = 32 * MIB
SHM_BYTES = 8 * MIB
_TMPFS_OPTS = "rw,noexec,nosuid,nodev"
TMPFS = {
    WORKDIR: f"{_TMPFS_OPTS},size={WORK_TMPFS_BYTES},uid={SANDBOX_UID},gid={SANDBOX_UID},mode=0700",
    CONTAINER_TMP: f"{_TMPFS_OPTS},size={TMP_TMPFS_BYTES},mode=1777",
}

# Memory for the processes themselves. Lowest limit at which a full run passes
# with the 6.74.0 provider (`terraform validate` is the peak): 512 MiB on amd64
# (Task 3), 768 MiB under Rosetta emulation on Apple Silicon (OOM at 704 MiB,
# measured 2026-12-05). 1.5 GiB is 2x the emulated floor.
PROCESS_MEMORY_BYTES = 1536 * MIB
# tmpfs pages are charged to the container's memory cgroup and, with no swap,
# cannot be reclaimed: measured, 400 MiB written into a tmpfs under a 256 MiB
# limit got the container OOM-killed. So the limit covers every tmpfs at its
# full size on top of the process budget; a full tmpfs then fails with ENOSPC
# (a clean, reported error) instead of an OOM kill. Swap equals memory: no swap.
MEMORY_LIMIT_BYTES = PROCESS_MEMORY_BYTES + WORK_TMPFS_BYTES + TMP_TMPFS_BYTES + SHM_BYTES
MEMORY_LIMIT = f"{MEMORY_LIMIT_BYTES // MIB}m"  # 1608m

# Largest file any process may write (RLIMIT_FSIZE, bytes). The biggest file a
# run writes is Checkov's ~250 KB grammar cache; `init` symlinks the provider
# from the mirror instead of copying it. Below the tmpfs sizes, so one runaway
# file is stopped (EFBIG) before it fills an area.
MAX_FILE_BYTES = 16 * MIB

# Every container this module creates uses exactly these settings.
CONTAINER_KWARGS: dict = {
    "image": SANDBOX_IMAGE,
    "network_mode": "none",
    "user": f"{SANDBOX_UID}:{SANDBOX_UID}",
    "cap_drop": ["ALL"],
    "security_opt": ["no-new-privileges:true"],
    "mem_limit": MEMORY_LIMIT,
    "memswap_limit": MEMORY_LIMIT,
    "read_only": True,
    "tmpfs": TMPFS,
    "shm_size": SHM_BYTES,
    "stdin_open": True,  # the input tar arrives on stdin
    "nano_cpus": 1_000_000_000,  # 1 CPU
    "pids_limit": 256,
    "environment": {},  # nothing from the host environment, so no secrets
    "ulimits": [Ulimit(name="fsize", soft=MAX_FILE_BYTES, hard=MAX_FILE_BYTES)],
    # Container stdout/stderr is stored on the host by the log driver; cap it
    # (daemon defaults vary, and json-file is unbounded by default).
    "log_config": LogConfig(type="json-file", config={"max-size": "1m", "max-file": "1"}),
}

# Names become tar member paths; this keeps them flat inside /work.
FILE_NAME = re.compile(r"^[A-Za-z0-9_-]+\.tf$")
# The in-container runner caps each stream's JSON-encoded size at 2 MB
# (4 steps x 2 streams = 16 MB), so a valid result always fits.
MAX_RESULT_BYTES = 20_000_000
# Backstop for a silent attach socket; the container timeout normally ends it first.
SOCKET_SLACK_S = 30
PUMP_JOIN_S = 10
TAR_BLOCK = 512
LOG_TAIL_LINES = 50
MAX_LOG_BYTES = 8_000


class SandboxError(Exception):
    """The sandbox itself failed: no usable result was produced."""


class StepResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    exit_code: int
    timed_out: bool
    duration_ms: int
    stdout: str
    stderr: str


class SandboxResult(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_version: Literal[1] = Field(alias="schema")
    steps: list[StepResult]
    # A writable tmpfs filled up; the run stopped there. Absent in results
    # stored before Task 18, hence the default.
    disk_full: bool = False
    # Set by the host, not read from the container's output.
    timed_out: bool = False
    oom_killed: bool = False


_RESULT_KEYS = {"schema", "steps", "disk_full"}


def parse_result(raw: bytes | None) -> SandboxResult:
    """Parse the container's result bytes; raise SandboxError if missing or malformed."""
    if not raw:
        raise SandboxError("result missing")
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or not {"schema", "steps"} <= data.keys():
            raise ValueError("expected an object with 'schema' and 'steps'")
        if data.keys() - _RESULT_KEYS:
            raise ValueError(f"unexpected keys: {sorted(data.keys() - _RESULT_KEYS)}")
        return SandboxResult.model_validate(data)
    except (ValueError, ValidationError) as exc:  # JSONDecodeError is a ValueError
        raise SandboxError(f"result malformed: {exc}") from exc


def container_labels(run_id: str | None) -> dict[str, str]:
    labels = {LABEL_SANDBOX: "1"}
    if run_id is not None:
        labels[LABEL_RUN_ID] = str(uuid.UUID(run_id))  # only a well-formed run id becomes a label
    return labels


def run_sandbox(files: dict[str, str], timeout_s: int, run_id: str | None = None) -> SandboxResult:
    """Run init/validate/checkov over `files` in a locked-down container."""
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    archive = build_archive(files)
    labels = container_labels(run_id)
    client = docker.from_env()
    try:
        container = client.containers.create(**CONTAINER_KWARGS, labels=labels)
        try:
            return _run(container, archive, timeout_s)
        finally:
            remove_container(container)
    finally:
        client.close()


# The helpers below are shared with the cost runner (app.integrations.infracost),
# which runs a different image the same way.


def build_archive(files: dict[str, str], uid: int = SANDBOX_UID) -> bytes:
    """A tar of flat `*.tf` files owned by `uid` (sandbox stdin, or put_archive for the cost image)."""
    if not files:
        raise ValueError("no files to validate")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name in sorted(files):
            if not FILE_NAME.fullmatch(name):
                raise ValueError(f"invalid file name: {name!r}")
            data = files[name].encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            # put_archive keeps tar ownership, so the sandbox user owns the files.
            info.uid = info.gid = uid
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def start_and_wait(container: Container, timeout_s: int) -> bool:
    """Start the container and wait for it to exit. True if it was killed at the timeout."""
    container.start()
    started = monotonic()
    try:
        container.wait(timeout=timeout_s)
    except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError):
        # docker-py 7.x raises ConnectionError for a read timeout as well as for
        # a broken connection. Only one that arrives after timeout_s can be the
        # timeout; an earlier one is a daemon/connection failure and propagates.
        if monotonic() - started < timeout_s:
            raise
        container.reload()  # raises if the daemon is gone
        if container.status == "running":
            container.kill()
            return True
        # Otherwise it exited right at the deadline: read its output normally.
    return False


class StreamPump(threading.Thread):
    """Send the input tar on a container's stdin, then collect its stdout and stderr.

    One attach socket carries both directions. With no TTY, Docker frames the
    output: an 8-byte header (stream id, 3 zero bytes, big-endian length) then
    the payload. stdout is kept up to `max_out` bytes (`overflow` is set past
    that); only the last MAX_LOG_BYTES of stderr are kept. Bytes past either
    limit are read and dropped, so the container never blocks on a full pipe.
    """

    def __init__(self, sock: socket.socket, data: bytes, max_out: int = MAX_RESULT_BYTES):
        super().__init__(name="sandbox-stream", daemon=True)
        self.sock, self.data, self.max_out = sock, data, max_out
        self.out, self.err = bytearray(), bytearray()
        self.overflow = False
        self.error: str | None = None

    def run(self) -> None:
        try:
            self.sock.sendall(self.data)
            self.sock.shutdown(socket.SHUT_WR)  # EOF on the container's stdin
        except OSError:
            pass  # it stopped reading (exited or killed); its output says why
        try:
            self._read_frames()
        except (OSError, ValueError) as exc:
            self.error = f"{type(exc).__name__}: {exc}"

    def _read_frames(self) -> None:
        while (header := self._read_exactly(8)) is not None:
            kind, length = header[0], struct.unpack(">I", header[4:])[0]
            if kind not in (1, 2) or header[1:4] != b"\0\0\0":
                raise ValueError(f"unexpected stream header {header!r}")
            while length:
                chunk = self.sock.recv(min(length, 65536))
                if not chunk:
                    raise ValueError("stream ended inside a frame")
                length -= len(chunk)
                self._keep(kind, chunk)

    def _keep(self, kind: int, chunk: bytes) -> None:
        if kind == 1:
            room = self.max_out - len(self.out)
            self.out += chunk[:max(room, 0)]
            self.overflow = self.overflow or len(chunk) > room
        else:
            self.err += chunk
            del self.err[:-MAX_LOG_BYTES]

    def _read_exactly(self, n: int) -> bytes | None:
        """n bytes, or None at a clean end of stream."""
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                if buf:
                    raise ValueError("stream ended inside a frame header")
                return None
            buf += chunk
        return buf

    def stderr_tail(self) -> str:
        text = bytes(self.err).decode("utf-8", "replace")
        return f"\n--- container stderr (last {MAX_LOG_BYTES} bytes) ---\n{text}"


def _raw_socket(attached) -> socket.socket:
    # docker-py returns socket.SocketIO over the daemon connection; the pump
    # needs the socket itself for sendall and the half-close.
    return getattr(attached, "_sock", attached)


def close_attached(attached) -> None:
    """Close an attach socket: docker-py's HTTP response first, then the socket.

    Measured: if the response outlives its socket and the client is closed
    (run_sandbox does both), garbage-collecting it raises "I/O operation on
    closed file" (29 of 30 runs); closing the response first, 0 of 30.
    """
    sock = _raw_socket(attached)  # first: closing the response clears attached._sock
    response = getattr(attached, "_response", None)  # set by docker-py for unix sockets
    if response is not None:
        response.close()
    sock.close()


def _run(container: Container, archive: bytes, timeout_s: int) -> SandboxResult:
    """Attach, start the created container, exchange the streams and read the outcome."""
    # Attach before start, so no output is missed.
    attached = container.attach_socket(params={"stdin": 1, "stdout": 1, "stderr": 1, "stream": 1})
    sock = _raw_socket(attached)
    try:
        sock.settimeout(timeout_s + SOCKET_SLACK_S)
        pump = StreamPump(sock, archive)
        pump.start()
        timed_out = start_and_wait(container, timeout_s)
        # The stream ends when the container exits (or is killed).
        pump.join(PUMP_JOIN_S)
    finally:
        close_attached(attached)  # also unblocks a pump still waiting in recv
    if timed_out:
        return SandboxResult(schema_version=1, steps=[], timed_out=True)
    if pump.is_alive():
        raise SandboxError(f"container output did not end after exit{pump.stderr_tail()}")

    container.reload()
    state = container.attrs["State"]
    if pump.overflow:
        raise SandboxError(f"result too large (over {MAX_RESULT_BYTES} bytes){pump.stderr_tail()}")
    if pump.error:
        raise SandboxError(f"container output unreadable: {pump.error}{pump.stderr_tail()}")
    raw = bytes(pump.out)
    if not raw and state.get("OOMKilled"):
        raise SandboxError(f"memory limit exceeded ({MEMORY_LIMIT}){pump.stderr_tail()}")
    try:
        result = parse_result(raw)
    except SandboxError as exc:
        raise SandboxError(f"{exc} (exit code {state.get('ExitCode')}){pump.stderr_tail()}") from exc
    # A child (e.g. the provider) can be OOM-killed while runner.py survives.
    return result.model_copy(update={"oom_killed": bool(state.get("OOMKilled"))})


def read_file(container: Container, path: str, max_bytes: int) -> bytes | None:
    """One regular file's bytes from the container, or None if it does not exist."""
    name = posixpath.basename(path)
    try:
        stream, stat = container.get_archive(path)
    except docker.errors.NotFound:
        return None
    # The container's contents are untrusted: a compromised tool could swap
    # the file for a symlink, directory or huge file.
    size = stat.get("size")
    if stat.get("linkTarget") or not isinstance(size, int) or size < 0:
        raise SandboxError(f"{name} is not a regular file: {stat}{_logs(container)}")
    if size > max_bytes:
        raise SandboxError(f"{name} too large ({size} bytes){_logs(container)}")
    buf = io.BytesIO()
    limit = _archive_bound(size)
    for chunk in stream:
        buf.write(chunk)
        if buf.tell() > limit:
            raise SandboxError(f"{name} archive exceeds {limit} bytes for a {size}-byte file")
    buf.seek(0)
    try:
        with tarfile.open(fileobj=buf) as tar:
            members = tar.getmembers()
            if len(members) != 1:
                raise SandboxError(f"{name} archive has {len(members)} members")
            member = members[0]
            if member.name != name or not member.isreg() or member.size != size:
                raise SandboxError(f"unexpected archive member {member.name!r} (type {member.type!r})")
            fh = tar.extractfile(member)
            assert fh is not None  # guaranteed for a regular file
            return fh.read()
    except tarfile.TarError as exc:
        raise SandboxError(f"{name} archive unreadable: {exc}") from exc


def _archive_bound(size: int) -> int:
    """Largest tar the daemon can send for one file of `size` bytes.

    Measured: header block + data padded to whole blocks + two end blocks.
    One PAX header (two blocks) is allowed in case the daemon emits one.
    """
    data = -(-size // TAR_BLOCK) * TAR_BLOCK
    return TAR_BLOCK + data + 2 * TAR_BLOCK + 2 * TAR_BLOCK


def _logs(container: Container) -> str:
    """Last lines of container output, size-capped, for error messages."""
    try:
        text = container.logs(tail=LOG_TAIL_LINES)[-MAX_LOG_BYTES:].decode("utf-8", "replace")
    except docker.errors.APIError as exc:
        text = f"<logs unavailable: {exc}>"
    return f"\n--- container logs (last {LOG_TAIL_LINES} lines) ---\n{text}"


def remove_container(container: Container) -> None:
    # Must not mask an exception already propagating from the try block.
    try:
        container.remove(force=True)
    except docker.errors.APIError:
        log.exception("failed to remove container %s", container.id)
