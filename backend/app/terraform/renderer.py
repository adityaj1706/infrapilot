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

# The static files the renderer can emit, in output order. One
# `service_<name>.tf` per service is inserted after network.tf; its name is
# fixed text around a NAME_PATTERN-validated service name, so the set of file
# names is still structural, never free input (CLAUDE.md invariant 2).
OUTPUT_FILES = (
    "versions.tf",
    "providers.tf",
    "variables.tf",
    "network.tf",
    "database.tf",
    "storage.tf",
    "outputs.tf",
)

# AWS limit for bucket_prefix; Terraform appends a 26-character unique suffix.
BUCKET_PREFIX_MAX = 37
# AWS limit for an RDS DB instance identifier.
DB_IDENTIFIER_MAX = 63
# AWS limits for the names the service template builds.
ALB_NAME_MAX = 32  # aws_lb.name and aws_lb_target_group.name
IAM_ROLE_NAME_MAX = 64  # aws_iam_role.name
# The VPC CIDR the network template fixes; an internal ALB admits only this.
VPC_CIDR = "10.0.0.0/16"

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


def service_names(project: str, environment: str, service: str) -> dict[str, str]:
    """AWS resource names for one service, each within its AWS length limit.

    An ALB and a target group name are capped at 32 characters, an IAM role at
    64; the ECS cluster, service and task family allow 255, so the base fits.
    `ident` is the service name as a Terraform identifier (no hyphens), used for
    the per-service variable names only; resource labels keep the raw name, as
    the bucket and database templates do.
    """
    base = f"{project}-{environment}-{service}"
    # The ALB and target-group name carries an "ip-" tag: it keeps the name from
    # starting with the AWS-reserved "internal-" prefix (which a project named
    # "internal-..." would otherwise hit) and marks the resource as infrapilot's.
    return {
        "ident": service.replace("-", "_"),
        "lb_name": _shorten(f"ip-{base}", ALB_NAME_MAX),
        "exec_role_name": _shorten(f"{base}-exec", IAM_ROLE_NAME_MAX),
        "task_role_name": _shorten(f"{base}-task", IAM_ROLE_NAME_MAX),
        "log_group": f"/ecs/{base}",
        "cluster_name": base,
        "family": base,
    }


def render(spec: InfraSpec) -> dict[str, str]:
    """Map output file name to file content for the given spec."""
    services = []
    for s in spec.services:
        names = service_names(spec.name, spec.environment, s.name)
        services.append({
            "svc": s,
            "grants": [g for g in spec.grants if g.service == s.name],
            "databases": [d.name for d in spec.databases],
            **names,
        })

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
        "services": services,
        "buckets": buckets,
        "databases": databases,
        "vpc_cidr": VPC_CIDR,
        "aws_provider_version": AWS_PROVIDER_VERSION,
        "terraform_required_version": TERRAFORM_REQUIRED_VERSION,
    }

    files: dict[str, str] = {}
    for name in OUTPUT_FILES:
        if name == "variables.tf" and not services:
            continue
        if name == "storage.tf" and not buckets:
            continue
        if name == "database.tf" and not databases:
            continue
        files[name] = _env.get_template(f"{name}.j2").render(context)
        # One service_<name>.tf per service, rendered from the one template,
        # emitted right after network.tf (blueprint section 6 file layout).
        if name == "network.tf":
            for service in services:
                files[f"service_{service['svc'].name}.tf"] = _env.get_template(
                    "service.tf.j2"
                ).render(context, service=service)
    return files
