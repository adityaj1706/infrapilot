"""InfraSpec: the typed description of what the user asked for.

This is the central contract. The LLM must produce it, templates consume it,
and repairs patch it. Every string that reaches a template is an enum or
matches NAME_PATTERN, so no value can break out of an HCL string.
"""
from __future__ import annotations

import hashlib
import json
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

NAME_PATTERN = r"^[a-z][a-z0-9-]{1,30}$"
# S3 rejects bucket names that start with these; names become bucket prefixes.
RESERVED_NAME_PREFIXES = ("xn--", "sthree-", "amzn-s3-demo-")


def _aws_name_rules(value: str) -> str:
    """Rules AWS applies to the names built from spec names.

    RDS identifiers and snapshot names may not contain "--" or end with "-",
    and S3 reserves some bucket name prefixes. Enforcing them here means every
    valid spec renders: the renderer never has to reject or rewrite a name.
    """
    # Reserved prefixes first: "xn--shop" should name the prefix, not the "--".
    if value.startswith(RESERVED_NAME_PREFIXES):
        raise ValueError(f"name must not start with an S3-reserved prefix {RESERVED_NAME_PREFIXES}")
    if "--" in value:
        raise ValueError("name must not contain consecutive hyphens ('--')")
    if value.endswith("-"):
        raise ValueError("name must not end with a hyphen")
    return value


Name = Annotated[str, Field(pattern=NAME_PATTERN), AfterValidator(_aws_name_rules)]
ShortText = Annotated[str, Field(min_length=1, max_length=300)]


class Strict(BaseModel):
    """Unknown fields are an error, so LLM typos fail loudly."""

    model_config = ConfigDict(extra="forbid")


class Network(Strict):
    nat_gateway: Literal["none", "single"] = "single"


class Autoscaling(Strict):
    min: int = Field(1, ge=1, le=10)
    max: int = Field(2, ge=1, le=20)
    target_cpu: int = Field(60, ge=20, le=90)

    @model_validator(mode="after")
    def _max_not_below_min(self) -> Autoscaling:
        if self.max < self.min:
            raise ValueError("autoscaling.max must be >= autoscaling.min")
        return self


class Service(Strict):
    name: Name
    port: int = Field(3000, ge=1, le=65535)
    cpu: Literal[256, 512, 1024] = 256
    memory: Literal[512, 1024, 2048] = 512
    public: bool = True
    autoscaling: Autoscaling = Field(default_factory=Autoscaling)


class Database(Strict):
    name: Name
    engine: Literal["postgres"] = "postgres"
    engine_version: Literal["15", "16"] = "16"
    instance_class: Literal["db.t4g.micro", "db.t4g.small", "db.t4g.medium"] = "db.t4g.micro"
    storage_gb: int = Field(20, ge=20, le=200)
    multi_az: bool = False
    backup_days: int = Field(7, ge=0, le=35)
    deletion_protection: bool = True


class Bucket(Strict):
    name: Name
    versioning: bool = True
    encryption: bool = True
    public_read: bool = False


class Grant(Strict):
    service: Name
    bucket: Name
    mode: Literal["read", "read_write"] = "read"


class Unsupported(Strict):
    request: ShortText
    reason: ShortText


class InfraSpec(Strict):
    version: Literal[1] = 1
    name: Name
    region: Literal["us-east-1", "us-west-2", "eu-west-1", "ap-south-1"] = "us-east-1"
    environment: Literal["dev", "staging", "prod"] = "dev"
    network: Network = Field(default_factory=Network)
    services: list[Service] = Field(default_factory=list, max_length=2)
    databases: list[Database] = Field(default_factory=list, max_length=1)
    buckets: list[Bucket] = Field(default_factory=list, max_length=3)
    grants: list[Grant] = Field(default_factory=list, max_length=6)
    # JSON pointers (e.g. "/databases/0/engine") to fields the user stated.
    # Repairs may not change these or anything beneath them.
    explicit: list[str] = Field(default_factory=list, max_length=50)
    assumptions: list[ShortText] = Field(default_factory=list, max_length=20)
    unsupported: list[Unsupported] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def _cross_checks(self) -> InfraSpec:
        for kind, items in (
            ("service", self.services),
            ("database", self.databases),
            ("bucket", self.buckets),
        ):
            names = [i.name for i in items]
            if len(names) != len(set(names)):
                raise ValueError(f"duplicate {kind} name")

        service_names = {s.name for s in self.services}
        bucket_names = {b.name for b in self.buckets}
        for g in self.grants:
            if g.service not in service_names:
                raise ValueError(f"grant references unknown service '{g.service}'")
            if g.bucket not in bucket_names:
                raise ValueError(f"grant references unknown bucket '{g.bucket}'")

        # Fargate tasks sit in private subnets and need outbound access to
        # pull their image; the MVP provides that through one NAT gateway.
        if self.services and self.network.nat_gateway == "none":
            raise ValueError("services require network.nat_gateway = 'single'")

        data = self.model_dump()
        for pointer in self.explicit:
            resolve_pointer(data, pointer)  # raises ValueError if it does not resolve
        return self

    @property
    def has_components(self) -> bool:
        return bool(self.services or self.databases or self.buckets)

    def spec_hash(self) -> str:
        """Hash of the infrastructure-relevant fields only.

        Used by the repair loop to detect that a patch led back to a spec
        already tried.
        """
        data = self.model_dump(exclude={"explicit", "assumptions", "unsupported"})
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def split_pointer(pointer: str) -> list[str]:
    if not pointer.startswith("/") or pointer.endswith("/"):
        raise ValueError(f"invalid pointer '{pointer}'")
    return pointer[1:].split("/")


def resolve_pointer(data: Any, pointer: str) -> Any:
    """Return the value at a JSON pointer, or raise ValueError."""
    current = data
    for part in split_pointer(pointer):
        if isinstance(current, list):
            if not part.isdigit() or int(part) >= len(current):
                raise ValueError(f"pointer '{pointer}' does not resolve")
            current = current[int(part)]
        elif isinstance(current, dict):
            if part not in current:
                raise ValueError(f"pointer '{pointer}' does not resolve")
            current = current[part]
        else:
            raise ValueError(f"pointer '{pointer}' does not resolve")
    return current
