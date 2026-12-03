"""Task 11: findings from the real sandbox. Needs Docker and the image (`make test-integration`).

The unit tests read recorded output; these read what the image's Checkov and
Terraform print today, so a tool upgrade that changes the report shape or
fires a new check on our templates fails here.
"""
import json
from pathlib import Path

import pytest

from app.findings.models import FindingClass
from app.findings.normalise import findings_from_result
from app.findings.repair import auto_fixable, plan_repair
from app.findings.rules import PUBLIC_PROD_LB, RULES, classify_for_spec
from app.sandbox import outcome
from app.sandbox.runner import run_sandbox
from app.spec.models import InfraSpec
from app.terraform.renderer import render

pytestmark = pytest.mark.docker

FIXTURES = Path(__file__).parent.parent / "fixtures"
SPECS = sorted((FIXTURES / "specs").glob("*.json"))


@pytest.mark.parametrize("spec_path", SPECS, ids=[p.stem for p in SPECS])
def test_template_output_yields_only_classified_findings(spec_path):
    spec = InfraSpec.model_validate(json.loads(spec_path.read_text()))
    result = run_sandbox(render(spec), 120)
    assert outcome.failure(result) is None
    findings = findings_from_result(result)
    assert findings, "Checkov reports some baseline checks on every template"
    assert {f.tool for f in findings} == {"checkov"}  # templates format and validate cleanly
    assert {f.check_id for f in findings} <= set(RULES), "a new check fired: classify it in rules.py"
    assert FindingClass.INTERNAL not in {f.finding_class for f in findings}


def test_service_stack_validates_and_its_findings_drive_the_repair_loop():
    """Task 13 acceptance: a network + service + database + bucket spec validates
    in the sandbox, every Checkov finding is classified, and the auto_fix findings
    (the database's insecure defaults) become patches the repair loop would apply."""
    spec = InfraSpec.model_validate(json.loads((FIXTURES / "specs" / "api-stack.json").read_text()))
    assert spec.services and spec.databases and spec.buckets  # the full stack

    result = run_sandbox(render(spec), 120)
    assert outcome.failure(result) is None  # fmt + init + validate all pass
    findings = findings_from_result(result)
    assert {f.check_id for f in findings} <= set(RULES)
    assert FindingClass.INTERNAL not in {f.finding_class for f in findings}

    # api-stack is prod with a public service: real Checkov names the load
    # balancer aws_lb.web, so the WAF and access-log checks become decisions.
    decided = {(f.check_id, f.resource): f.finding_class
               for f in classify_for_spec(spec, findings) if f.check_id in PUBLIC_PROD_LB}
    assert decided == {("CKV2_AWS_28", "aws_lb.web"): FindingClass.NEEDS_USER,
                       ("CKV_AWS_91", "aws_lb.web"): FindingClass.NEEDS_USER}

    # The repair loop acts on the database defaults (backups off, no deletion
    # protection); the service's own findings are baseline/needs_user, not auto_fix.
    fixable = auto_fixable(findings)
    assert {f.check_id for f in fixable} == {"CKV_AWS_133", "CKV_AWS_293"}
    plan = plan_repair(spec, findings)
    assert {p.path for p in plan.applied} == {
        "/databases/0/backup_days", "/databases/0/deletion_protection"
    }
    # Re-rendering and re-scanning the patched spec clears those findings: progress.
    repaired = findings_from_result(run_sandbox(render(plan.spec), 120))
    assert not auto_fixable(repaired)


def test_public_bucket_is_flagged_as_fixable():
    """The public_read bucket in site-assets triggers the public-access rules a repair can fix."""
    spec = InfraSpec.model_validate(json.loads(
        (Path(__file__).parent.parent / "fixtures" / "specs" / "site-assets.json").read_text()))
    findings = findings_from_result(run_sandbox(render(spec), 120))
    public = {f.check_id for f in findings if f.resource.endswith("public-www")
              and f.finding_class == FindingClass.AUTO_FIX}
    assert {"CKV_AWS_54", "CKV_AWS_56", "CKV_AWS_70"} <= public
