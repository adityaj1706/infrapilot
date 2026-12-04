"""Host side of the sandbox: run the sandbox image over a set of .tf files.

The container runs the image's fixed entrypoint (sandbox/runner.py) and
nothing else: this module never passes a command (CLAUDE.md invariant 5).
Files go in and result.json comes out only through the Docker archive API,
so no host path is ever mounted (invariant 6).
"""
from __future__ import annotations

import io
import json
import logging
import posixpath
import re
import tarfile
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
RESULT_PATH = f"{WORKDIR}/result.json"

# Blueprint sandbox timeout for the whole container run.
SANDBOX_TIMEOUT_S = 120

# Labels on every sandbox container, so a leftover one can be traced to its run.
LABEL_SANDBOX = "infrapilot.sandbox"
LABEL_RUN_ID = "infrapilot.run_id"

# Measured with the 6.74.0 provider: `terraform validate` holds ~590 MiB RSS;
# full runs pass reliably at 512 MiB and get OOM-killed at 448 MiB and below.
# 1 GiB gives 2x the lowest clean limit. Swap equals memory, so no swap.
MEMORY_LIMIT = "1g"

# Largest file any process may write (RLIMIT_FSIZE, bytes). The biggest file a
# run writes is result.json (<= 16 MB); `init` symlinks the provider from the
# mirror instead of copying it (verified: .terraform is 66 bytes). This bounds
# each file, not total disk use; the container's writable layer has no quota.
MAX_FILE_BYTES = 64 * 1024 * 1024

# Every container this module creates uses exactly these settings.
CONTAINER_KWARGS: dict = {
    "image": SANDBOX_IMAGE,
    "network_mode": "none",
    "user": f"{SANDBOX_UID}:{SANDBOX_UID}",
    "cap_drop": ["ALL"],
    "security_opt": ["no-new-privileges:true"],
    "mem_limit": MEMORY_LIMIT,
    "memswap_limit": MEMORY_LIMIT,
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
TAR_BLOCK = 512
LOG_TAIL_LINES = 50
MAX_LOG_BYTES = 8_000


class SandboxError(Exception):
    """The sandbox itself failed: no usable result.json was produced."""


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
    # Set by the host, not read from result.json.
    timed_out: bool = False
    oom_killed: bool = False


def parse_result(raw: bytes | None) -> SandboxResult:
    """Parse result.json bytes; raise SandboxError if missing or malformed."""
    if raw is None:
        raise SandboxError("result.json missing")
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or not {"schema", "steps"} <= data.keys():
            raise ValueError("expected an object with 'schema' and 'steps'")
        if data.keys() - {"schema", "steps"}:
            raise ValueError(f"unexpected keys: {sorted(data.keys() - {'schema', 'steps'})}")
        return SandboxResult.model_validate(data)
    except (ValueError, ValidationError) as exc:  # JSONDecodeError is a ValueError
        raise SandboxError(f"result.json malformed: {exc}") from exc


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
            if not container.put_archive(WORKDIR, archive):
                raise SandboxError("copying files into the container failed")
            return _run(container, timeout_s)
        finally:
            remove_container(container)
    finally:
        client.close()


# The helpers below are shared with the cost runner (app.integrations.infracost),
# which runs a different image the same way.


def build_archive(files: dict[str, str], uid: int = SANDBOX_UID) -> bytes:
    """A tar of flat `*.tf` files owned by `uid`, for put_archive."""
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


def _run(container: Container, timeout_s: int) -> SandboxResult:
    """Start the created container and turn its outcome into a result."""
    if start_and_wait(container, timeout_s):
        return SandboxResult(schema_version=1, steps=[], timed_out=True)

    container.reload()
    state = container.attrs["State"]
    raw = _read_result(container)
    if raw is None and state.get("OOMKilled"):
        raise SandboxError(f"memory limit exceeded ({MEMORY_LIMIT}){_logs(container)}")
    try:
        result = parse_result(raw)
    except SandboxError as exc:
        raise SandboxError(f"{exc} (exit code {state.get('ExitCode')}){_logs(container)}") from exc
    # A child (e.g. the provider) can be OOM-killed while runner.py survives.
    return result.model_copy(update={"oom_killed": bool(state.get("OOMKilled"))})


def _read_result(container: Container) -> bytes | None:
    return read_file(container, RESULT_PATH, MAX_RESULT_BYTES)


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
