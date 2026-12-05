"""The README.md committed next to the Terraform files. Pure.

The text around the values is fixed (templates/README.md.j2). Every value a
user or the LLM wrote goes through the same escaping as the PR description
(`pr_description.code`): an inline code span, shown literally, never a link,
image, HTML or mention. Fixed text and numbers are passed as they are.
"""
from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from app.runs.pr_description import PublishRun, accepted_line, code, cost_line, summary_lines
from app.spec.models import InfraSpec
from app.terraform.renderer import db_identifier

_env = Environment(
    loader=FileSystemLoader(Path(__file__).parent / "templates"),
    undefined=StrictUndefined,
    autoescape=False,  # noqa: S701 - output is Markdown; values are escaped by code() before rendering
    keep_trailing_newline=True,
    trim_blocks=True,
    lstrip_blocks=True,
)


def render_readme(run: PublishRun, *, folder: str, project_name: str) -> str:
    spec = InfraSpec.model_validate(run.spec)
    return _env.get_template("README.md.j2").render(
        project=code(project_name, 100),
        folder=folder,  # built by github.project_folder: [a-z0-9-] and digits only
        run_id=run.id,
        summary=summary_lines(spec),
        assumptions=[code(a, 300) for a in spec.assumptions],
        unsupported=[f"{code(u.request, 300)}: {code(u.reason, 300)}" for u in spec.unsupported],
        accepted=[accepted_line(f) for f in run.approval.findings],
        cost=cost_line(run.cost),
        # Identifiers come from the renderer's own function: fixed text around
        # regex-validated names, the same string the database template uses.
        databases=[db_identifier(spec.name, spec.environment, d.name) for d in spec.databases],
        unencrypted=[code(b.name, 100) for b in spec.buckets if not b.encryption],
        has_buckets=bool(spec.buckets),
        has_services=bool(spec.services),
    )
