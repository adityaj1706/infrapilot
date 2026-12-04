"""Cost estimate: run the Infracost v0.10 CLI over a run's final .tf files.

Built like the sandbox (app.sandbox.runner): the image's fixed entrypoint is
the only command (`infracost breakdown --path /work --format json --out-file
/out/infracost.json`, see infracost/Dockerfile), files go in and the report
comes out through the Docker archive API, and the container is always removed.

Two differences, both needed: outbound network is allowed (the CLI asks
pricing.api.infracost.io for prices), and the container gets exactly one
secret, INFRACOST_API_KEY, from the worker. It never appears in a log line,
an error message, an event or the stored estimate.

What Infracost receives: resource attributes needed for pricing (types,
sizes, region), not the files. Variables without defaults (container image)
are left unset: v0.10 ignores them, and no price depends on them.
"""
from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

import docker
import docker.errors
from docker.models.containers import Container
from docker.types import LogConfig, Ulimit
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from app.sandbox.runner import (
    LABEL_RUN_ID,
    SandboxError,
    build_archive,
    read_file,
    remove_container,
    start_and_wait,
)

INFRACOST_IMAGE = "infrapilot-infracost:dev"
# Must match INFRACOST_VERSION in infracost/Dockerfile (a unit test checks).
# Part of the cache key: a new CLI may price the same files differently.
INFRACOST_VERSION = "v0.10.54"
INFRACOST_UID = 65532  # distroless "nonroot"
WORKDIR = "/work"
OUTPUT_PATH = "/out/infracost.json"

# A real run takes about 2 s; the rest is slack for a slow pricing API.
INFRACOST_TIMEOUT_S = 60
# Measured on two-services (69 resources): OOM-killed at 16 MiB, passes at 24 MiB.
MEMORY_LIMIT = "256m"
# The two-services report is 30 KB.
MAX_OUTPUT_BYTES = 5_000_000
MAX_MESSAGE_CHARS = 500
LOG_TAIL_LINES = 20

LABEL_INFRACOST = "infrapilot.infracost"

# The output schema this module was written against (top-level "version").
OUTPUT_SCHEMA_VERSION = "0.2"

CONTAINER_KWARGS: dict = {
    "image": INFRACOST_IMAGE,
    # Egress is needed for the pricing API. An allowlist for that one host is P2
    # (blueprint 7); until then this is Docker's default bridge network.
    "network_mode": "bridge",
    "user": f"{INFRACOST_UID}:{INFRACOST_UID}",
    "cap_drop": ["ALL"],
    "security_opt": ["no-new-privileges:true"],
    "mem_limit": MEMORY_LIMIT,
    "memswap_limit": MEMORY_LIMIT,
    "nano_cpus": 1_000_000_000,  # 1 CPU
    "pids_limit": 128,
    "ulimits": [Ulimit(name="fsize", soft=MAX_OUTPUT_BYTES * 2, hard=MAX_OUTPUT_BYTES * 2)],
    "log_config": LogConfig(type="json-file", config={"max-size": "1m", "max-file": "1"}),
}

UnavailableReason = Literal["no_api_key", "timeout", "error"]


class InfracostError(Exception):
    """No usable estimate. The message is safe to store: the key is redacted."""

    def __init__(self, reason: UnavailableReason, message: str):
        super().__init__(message)
        self.reason: UnavailableReason = reason


# --- what we store on runs.cost (and the API returns) -----------------------


class CostResource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str  # Terraform address, e.g. aws_db_instance.orders
    type: str
    monthly_cost: Decimal | None  # None: priced only by usage
    usage_based: bool  # has charges that depend on usage, not included in the total
    price_not_found: bool  # Infracost had no price for a component: the total is too low


class CostEstimate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Literal["infracost"] = "infracost"
    currency: str
    monthly_total: Decimal  # list prices, fixed charges only
    resources: list[CostResource]  # priced resources, most expensive first
    free_resources: int  # resources AWS does not charge for (VPC, subnets, IAM, ...)
    unsupported: dict[str, int]  # resource type -> count Infracost cannot price
    files_hash: str  # cache key, with infracost_version
    infracost_version: str
    estimated_at: datetime


class CostUnavailable(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Literal["unavailable"] = "unavailable"
    reason: UnavailableReason
    message: str


StoredCost = CostEstimate | CostUnavailable


# --- the parts of Infracost's JSON we read ----------------------------------
# extra="ignore": the report has many fields we do not use. Missing cost
# fields default to None (v0.10 omits monthlyCost on usage-only resources).


class _Component(BaseModel):
    usageBased: bool = False
    priceNotFound: bool = False


class _Part(BaseModel):
    """A resource or one of its subresources (e.g. an S3 storage class)."""

    costComponents: list[_Component] | None = None
    subresources: list[_Part] | None = None

    def components(self) -> list[_Component]:
        found = list(self.costComponents or [])
        for sub in self.subresources or []:
            found.extend(sub.components())
        return found


class _Resource(_Part):
    name: str
    resourceType: str  # subresources have none
    monthlyCost: Decimal | None = None


class _Breakdown(BaseModel):
    resources: list[_Resource] = Field(default_factory=list)


class _Project(BaseModel):
    breakdown: _Breakdown


class _Summary(BaseModel):
    totalNoPriceResources: int
    unsupportedResourceCounts: dict[str, int] | None = None


class _Output(BaseModel):
    version: Literal["0.2"]
    currency: str = Field(min_length=3, max_length=3)
    totalMonthlyCost: Decimal
    projects: list[_Project] = Field(min_length=1, max_length=1)
    summary: _Summary


def files_hash(files: dict[str, str]) -> str:
    """Hash of the exact files estimated. Same files and CLI version -> same estimate."""
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(name.encode() + b"\0" + hashlib.sha256(files[name].encode()).digest())
    return h.hexdigest()


def parse_output(raw: bytes, *, files_hash: str, estimated_at: datetime) -> CostEstimate:
    """Turn Infracost's JSON report into what we store. Raises InfracostError."""
    try:
        out = _Output.model_validate_json(raw)
    except ValidationError as exc:
        raise InfracostError("error", f"Infracost report unreadable: {_short(str(exc))}") from exc
    resources = [
        CostResource(
            name=r.name, type=r.resourceType, monthly_cost=r.monthlyCost,
            usage_based=any(c.usageBased for c in r.components()),
            price_not_found=any(c.priceNotFound for c in r.components()),
        )
        for r in out.projects[0].breakdown.resources
    ]
    resources.sort(key=lambda r: (-(r.monthly_cost or Decimal(0)), r.name))
    return CostEstimate(
        currency=out.currency, monthly_total=out.totalMonthlyCost, resources=resources,
        free_resources=out.summary.totalNoPriceResources,
        unsupported=dict(out.summary.unsupportedResourceCounts or {}),
        files_hash=files_hash, infracost_version=INFRACOST_VERSION, estimated_at=estimated_at,
    )


def container_labels(run_id: str | None) -> dict[str, str]:
    labels = {LABEL_INFRACOST: "1"}
    if run_id is not None:
        labels[LABEL_RUN_ID] = str(uuid.UUID(run_id))
    return labels


def run_infracost(files: dict[str, str], run_id: str | None = None, *, api_key: SecretStr,
                  timeout_s: int = INFRACOST_TIMEOUT_S) -> CostEstimate:
    """Estimate the monthly cost of `files`. Raises InfracostError (or a Docker error)."""
    if timeout_s <= 0:
        raise ValueError("timeout_s must be positive")
    key = api_key.get_secret_value()
    if not key.strip():
        raise InfracostError("no_api_key", "INFRACOST_API_KEY is not set")
    archive = build_archive(files, uid=INFRACOST_UID)
    fhash = files_hash(files)
    client = docker.from_env()
    try:
        container = client.containers.create(
            **CONTAINER_KWARGS, labels=container_labels(run_id),
            environment={"INFRACOST_API_KEY": key},  # the only variable from the worker
        )
        try:
            if not container.put_archive(WORKDIR, archive):
                raise InfracostError("error", "copying files into the cost container failed")
            raw = _collect(container, timeout_s, key)
        finally:
            remove_container(container)
    finally:
        client.close()
    return parse_output(raw, files_hash=fhash, estimated_at=datetime.now(UTC))


def _collect(container: Container, timeout_s: int, key: str) -> bytes:
    """Run the container and return the report bytes, or raise InfracostError."""
    if start_and_wait(container, timeout_s):
        raise InfracostError("timeout", f"Infracost did not finish within {timeout_s} s")
    container.reload()
    state = container.attrs["State"]
    try:
        raw = read_file(container, OUTPUT_PATH, MAX_OUTPUT_BYTES)
    except SandboxError as exc:
        raise InfracostError("error", redact(_short(str(exc)), key)) from exc
    if state.get("OOMKilled"):
        raise InfracostError("error", f"Infracost exceeded its memory limit ({MEMORY_LIMIT})")
    code = state.get("ExitCode")
    if code != 0 or raw is None:
        # v0.10 exits 1 with a one-paragraph "Error: ..." on stderr (bad key, parse error).
        detail = redact(_stderr(container), key) or "no output"
        raise InfracostError("error", _short(f"Infracost exited with code {code}: {detail}"))
    return raw


def _stderr(container: Container) -> str:
    try:
        data = container.logs(stdout=False, stderr=True, tail=LOG_TAIL_LINES)
    except docker.errors.APIError:
        return ""
    return data[-4 * MAX_MESSAGE_CHARS:].decode("utf-8", "replace").strip()


def redact(text: str, key: str) -> str:
    return text.replace(key, "[redacted]") if key else text


def _short(text: str) -> str:
    return text if len(text) <= MAX_MESSAGE_CHARS else text[: MAX_MESSAGE_CHARS - 3] + "..."
