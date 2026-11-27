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
OUTPUT_FILES = (
    "versions.tf",
    "providers.tf",
    "network.tf",
    "database.tf",
    "storage.tf",
    "outputs.tf",
)

# AWS limit for bucket_prefix; Terraform appends a 26-character unique suffix.
BUCKET_PREFIX_MAX = 37
# AWS limit for an RDS DB instance identifier.
DB_IDENTIFIER_MAX = 63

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


def _shorten(base: str, max_len: int) -> str:
    """Return `base`, or a truncated form with a hash, at most `max_len` chars.

    The hash is of the full name, so two long names that share a beginning
    still give different results. Spec names contain no "--" and do not end
    in "-", so neither does the result.
    """
    if len(base) <= max_len:
        return base
    digest = hashlib.sha256(base.encode()).hexdigest()[:8]
    head = base[: max_len - len(digest) - 1].rstrip("-")
    return f"{head}-{digest}"


def bucket_prefix(project: str, environment: str, bucket: str) -> str:
    """Return a bucket_prefix of at most 37 characters, ending in '-'.

    Terraform adds a unique suffix at apply time, which gives global uniqueness
    without the random provider and keeps the rendered output deterministic.
    """
    return _shorten(f"{project}-{environment}-{bucket}", BUCKET_PREFIX_MAX - 1) + "-"


def db_identifier(project: str, environment: str, database: str) -> str:
    """Return a fixed RDS identifier of at most 63 characters.

    A fixed name (not identifier_prefix) lets the final snapshot name be
    derived from it in the template.
    """
    return _shorten(f"{project}-{environment}-{database}", DB_IDENTIFIER_MAX)


def render(spec: InfraSpec) -> dict[str, str]:
    """Map output file name to file content for the given spec."""
    if spec.services:
        raise NotImplementedError("the service template is not implemented yet")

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
    databases = [
        {"db": d, "identifier": db_identifier(spec.name, spec.environment, d.name)}
        for d in spec.databases
    ]
    context = {
        "spec": spec,
        "buckets": buckets,
        "databases": databases,
        "aws_provider_version": AWS_PROVIDER_VERSION,
        "terraform_required_version": TERRAFORM_REQUIRED_VERSION,
    }

    files: dict[str, str] = {}
    for name in OUTPUT_FILES:
        if name == "storage.tf" and not buckets:
            continue
        if name == "database.tf" and not databases:
            continue
        files[name] = _env.get_template(f"{name}.j2").render(context)
    return files
