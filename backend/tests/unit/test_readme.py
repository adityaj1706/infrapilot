"""Generated README.md (app.runs.readme): content, carry-over notes and escaping."""
from __future__ import annotations

import pytest

from app.runs.readme import render_readme
from app.terraform.renderer import db_identifier
from tests.unit.test_pr_description import SPEC, accepted, outside_code, run

FOLDER = "infra/shop-data-3"


def readme(r=None, project="Shop Data") -> str:
    return render_readme(r or run(findings=[accepted()]), folder=FOLDER, project_name=project)


def test_content_sections():
    md = readme()
    for expected in [
        "# Infrastructure for ` Shop Data `",
        "run `0f6c2c1e-0000-4000-8000-000000000001`",
        "## Summary", "Service ` api `: ECS Fargate", "Database ` main `",
        "## Assumptions", "- ` Region us-east-1 because none was given `",
        "## Not included (unsupported)", "` a Redis cache `: ` ElastiCache is not supported `",
        "## Accepted findings", "` CKV2_AWS_28 ` on ` aws_lb.api `", "Reason: ` Public by design `",
        "## Cost", "58.95",
        # the static-validation limits
        "Validated and policy-checked, not deployed", "Nobody ran `terraform plan` or `apply`",
        # the folder, keyed on the project
        f"`{FOLDER}/` belongs to this InfraPilot project", "`backend.tf`",
        "InfraPilot manages the generated files directly in this folder; other files and\n"
        "subfolders are never changed or deleted.",
    ]:
        assert expected in md, expected


def test_database_final_snapshot_and_destroy_notes():
    md = readme()
    ident = db_identifier("shop", "prod", "main")  # the identifier the template really uses
    assert f"RDS identifier: `{ident}`." in md
    assert "A final snapshot is always taken" in md
    assert "`<identifier>-final-<creation time>`" in md and f"`{ident}-final-20261205143000`" in md
    assert "bills for it until you delete it" in md
    assert "aws rds delete-db-snapshot --db-snapshot-identifier <name>" in md
    assert "Destroying a recreated database again" in md
    assert "`deletion_protection` must be applied as `false` first" in md
    assert md.index("terraform apply") < md.index("terraform destroy`.")


def test_no_database_no_snapshot_section():
    md = readme(run(spec={**SPEC, "databases": []}))
    assert "final snapshot" not in md and "deletion_protection" not in md


def test_ecs_cluster_per_service_note():
    md = readme()  # SPEC has one service
    assert "Each service gets its own ECS cluster with Container Insights enabled" in md
    assert "ECS services" not in readme(run(spec={**SPEC, "services": []}))


def test_s3_encryption_note():
    md = readme()  # SPEC's bucket has encryption: false
    assert "## S3 encryption" in md and "` uploads `: the spec says `encryption: false`" in md
    md = readme(run(spec={**SPEC, "buckets": [{"name": "uploads", "encryption": True}]}))
    assert "## S3 encryption" in md and "sets SSE-S3 (`AES256`) explicitly" in md
    assert "S3 encryption" not in readme(run(spec={**SPEC, "buckets": []}))


def test_empty_lists_and_unavailable_cost():
    md = readme(run(spec={**SPEC, "assumptions": [], "unsupported": []}, cost=None))
    assert md.count("None.") == 2
    assert "No open findings needed acceptance." in md and "Cost unavailable." in md


@pytest.mark.parametrize("hostile", [
    "@octocat please look", "#1 [click](https://evil.example) ![x](https://evil.example/a.png)",
    "<script>alert(1)</script>", "`` ` break out ```\n# Heading",
])
def test_user_text_is_escaped(hostile):
    r = run(findings=[accepted(reason=hostile, message=hostile)],
            spec={**SPEC, "assumptions": [hostile], "unsupported": [{"request": hostile, "reason": hostile}]})
    md = readme(r, project=hostile)
    rest = outside_code(md)
    for bad in ["@octocat", "#1", "](", "<script", "# Heading"]:
        assert bad not in rest, bad


def test_escape_check_can_fail():
    # The stripper sees unescaped text: the hostile test above is not vacuous.
    assert "@octocat" in outside_code("hello @octocat ` safe `")

