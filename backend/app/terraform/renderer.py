"""Render an InfraSpec into Terraform files using the Jinja2 templates.

This is the only place Terraform is produced (CLAUDE.md invariant 2). The
output file names come from the fixed tuple below, never from spec values.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from app.spec.models import InfraSpec
from app.terraform.versions import AWS_PROVIDER_VERSION, TERRAFORM_REQUIRED_VERSION

TEMPLATE_DIR = Path(__file__).parent / "templates"

# Every file the renderer can emit, in output order.
OUTPUT_FILES = ("versions.tf", "providers.tf", "network.tf", "storage.tf", "outputs.tf")

# AWS limit for bucket_prefix; Terraform appends a 26-character unique suffix.
BUCKET_PREFIX_MAX = 37
# S3 rejects bucket names starting with these (AWS bucket naming rules).
RESERVED_BUCKET_PREFIXES = ("xn--", "sthree-", "amzn-s3-demo-")

# Autoescape is for HTML. The output is HCL, and every value reaching a template
# is an enum, a bounded int, or matches NAME_PATTERN, so nothing needs escaping.
_env = Environment(
    loader=FileSystemLoader(TEMPLATE_DIR),
    undefined=StrictUndefined,
    autoescape=False,  # noqa: S701 - output is HCL, not HTML (see comment above)
    keep_trailing_newline=True,
    trim_blocks=True,
    lstrip_blocks=True,
)


def bucket_prefix(project: str, environment: str, bucket: str) -> str:
    """Return a bucket_prefix of at most 37 characters, ending in '-'.

    Terraform adds a unique suffix at apply time, which gives global uniqueness
    without the random provider and keeps the rendered output deterministic.
    Long names are truncated and given a hash of the full name, so two buckets
    in one spec cannot end up with the same prefix.
    """
    base = f"{project}-{environment}-{bucket}"
    if base.startswith(RESERVED_BUCKET_PREFIXES):
        raise ValueError(f"bucket prefix '{base}' starts with a prefix reserved by S3")
    if len(base) + 1 <= BUCKET_PREFIX_MAX:
        return f"{base}-"
    digest = hashlib.sha256(base.encode()).hexdigest()[:8]
    head = base[: BUCKET_PREFIX_MAX - len(digest) - 2].rstrip("-")
    return f"{head}-{digest}-"


def render(spec: InfraSpec) -> dict[str, str]:
    """Map output file name to file content for the given spec."""
    if spec.services or spec.databases:
        raise NotImplementedError("service and database templates are not implemented yet")

    buckets = [
        {
            "name": b.name,
            "prefix": bucket_prefix(spec.name, spec.environment, b.name),
            "versioning": b.versioning,
            "encryption": b.encryption,
            "public_read": b.public_read,
        }
        for b in spec.buckets
    ]
    context = {
        "spec": spec,
        "buckets": buckets,
        "aws_provider_version": AWS_PROVIDER_VERSION,
        "terraform_required_version": TERRAFORM_REQUIRED_VERSION,
    }

    files: dict[str, str] = {}
    for name in OUTPUT_FILES:
        if name == "storage.tf" and not buckets:
            continue
        files[name] = _env.get_template(f"{name}.j2").render(context)
    return files
