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
from app.findings.rules import RULES
from app.sandbox import outcome
from app.sandbox.runner import run_sandbox
from app.spec.models import InfraSpec
from app.terraform.renderer import render

pytestmark = pytest.mark.docker

SPECS = sorted((Path(__file__).parent.parent / "fixtures" / "specs").glob("*.json"))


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


def test_public_bucket_is_flagged_as_fixable():
    """The public_read bucket in site-assets triggers the public-access rules a repair can fix."""
    spec = InfraSpec.model_validate(json.loads(
        (Path(__file__).parent.parent / "fixtures" / "specs" / "site-assets.json").read_text()))
    findings = findings_from_result(run_sandbox(render(spec), 120))
    public = {f.check_id for f in findings if f.resource.endswith("public-www")
              and f.finding_class == FindingClass.AUTO_FIX}
    assert {"CKV_AWS_54", "CKV_AWS_56", "CKV_AWS_70"} <= public
