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
import re
import tarfile
from typing import Literal

import docker
import docker.errors
import requests
from docker.models.containers import Container
from pydantic import BaseModel, ConfigDict, Field, ValidationError

log = logging.getLogger(__name__)

SANDBOX_IMAGE = "infrapilot-sandbox:dev"
SANDBOX_UID = 10001
WORKDIR = "/work"
RESULT_PATH = f"{WORKDIR}/result.json"

# Measured with the 6.74.0 provider: `terraform validate` holds ~590 MiB RSS;
# full runs pass reliably at 512 MiB and get OOM-killed at 448 MiB and below.
# 1 GiB gives 2x the lowest clean limit. Swap equals memory, so no swap.
MEMORY_LIMIT = "1g"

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
}

# Names become tar member paths; this keeps them flat inside /work.
FILE_NAME = re.compile(r"^[A-Za-z0-9_-]+\.tf$")
# The in-container runner caps each stream at 2 MB (4 steps x 2 streams).
MAX_RESULT_BYTES = 20_000_000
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


def run_sandbox(files: dict[str, str], timeout_s: int) -> SandboxResult:
    """Run init/validate/checkov over `files` in a locked-down container."""
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    archive = _build_archive(files)
    client = docker.from_env()
    try:
        container = client.containers.create(**CONTAINER_KWARGS)
        try:
            if not container.put_archive(WORKDIR, archive):
                raise SandboxError("copying files into the container failed")
            return _run(container, timeout_s)
        finally:
            _remove(container)
    finally:
        client.close()


def _build_archive(files: dict[str, str]) -> bytes:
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
            info.uid = info.gid = SANDBOX_UID
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _run(container: Container, timeout_s: int) -> SandboxResult:
    """Start the created container and turn its outcome into a result."""
    container.start()
    try:
        container.wait(timeout=timeout_s)
    except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError):
        # docker-py 7.x raises ConnectionError on a read timeout. A real daemon
        # failure makes reload() raise too, so it is not mistaken for a timeout.
        container.reload()
        if container.status == "running":
            container.kill()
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
    try:
        stream, stat = container.get_archive(RESULT_PATH)
    except docker.errors.NotFound:
        return None
    if stat.get("size", 0) > MAX_RESULT_BYTES:
        raise SandboxError(f"result.json too large ({stat['size']} bytes){_logs(container)}")
    buf = io.BytesIO()
    for chunk in stream:
        buf.write(chunk)
        if buf.tell() > MAX_RESULT_BYTES + 1_000_000:  # allow for tar headers
            raise SandboxError("result.json archive too large")
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tar:
        member = tar.next()
        fh = tar.extractfile(member) if member else None
        if fh is None:
            raise SandboxError("result.json archive is empty or not a file")
        return fh.read()


def _logs(container: Container) -> str:
    """Last lines of container output, size-capped, for error messages."""
    try:
        text = container.logs(tail=LOG_TAIL_LINES)[-MAX_LOG_BYTES:].decode("utf-8", "replace")
    except docker.errors.APIError as exc:
        text = f"<logs unavailable: {exc}>"
    return f"\n--- container logs (last {LOG_TAIL_LINES} lines) ---\n{text}"


def _remove(container: Container) -> None:
    # Must not mask an exception already propagating from the try block.
    try:
        container.remove(force=True)
    except docker.errors.APIError:
        log.exception("failed to remove sandbox container %s", container.id)
