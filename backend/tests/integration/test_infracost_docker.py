"""Task 15: the real cost image (`make test-integration`; needs Docker and network).

The unit tests read recorded reports; these run today's image against the
pricing API, so a CLI or report-shape change fails here. The priced test
needs INFRACOST_API_KEY (environment or .env) and is skipped without it.
"""
import json
import uuid
from decimal import Decimal
from pathlib import Path

import docker
import pytest
from pydantic import SecretStr

from app.core.settings import Settings
from app.integrations.infracost import (
    INFRACOST_IMAGE,
    LABEL_INFRACOST,
    InfracostError,
    run_infracost,
)
from app.sandbox.runner import LABEL_RUN_ID
from app.spec.models import InfraSpec
from app.terraform.renderer import render

pytestmark = pytest.mark.docker

SPECS = Path(__file__).parent.parent / "fixtures" / "specs"


def files_for(name: str) -> dict[str, str]:
    return render(InfraSpec.model_validate(json.loads((SPECS / f"{name}.json").read_text())))


def api_key() -> SecretStr | None:
    # Settings needs DATABASE_URL; a placeholder is fine, nothing connects.
    key = Settings(database_url=SecretStr("unused")).infracost_api_key
    return key if key is not None and key.get_secret_value().strip() else None


@pytest.fixture(scope="module", autouse=True)
def image():
    client = docker.from_env()
    try:
        client.images.get(INFRACOST_IMAGE)  # a clear failure if `make infracost` was not run
    finally:
        client.close()


def leftovers(run_id: str) -> list:
    client = docker.from_env()
    try:
        return client.containers.list(all=True, filters={"label": [f"{LABEL_RUN_ID}={run_id}",
                                                                   f"{LABEL_INFRACOST}=1"]})
    finally:
        client.close()


@pytest.mark.skipif(api_key() is None, reason="INFRACOST_API_KEY not set")
@pytest.mark.parametrize(("spec", "priced"), [
    ("shop-data", {"aws_db_instance.orders"}),
    ("two-services", {"aws_nat_gateway.main", "aws_lb.api", "aws_ecs_service.api", "aws_db_instance.orders"}),
])
def test_real_key_prices_the_rendered_files(spec, priced):
    key = api_key()
    assert key is not None
    run_id = str(uuid.uuid4())
    est = run_infracost(files_for(spec), run_id, api_key=key)
    assert est.currency == "USD" and est.monthly_total > 0
    by_name = {r.name: r for r in est.resources}
    assert priced <= {n for n, r in by_name.items() if (r.monthly_cost or Decimal(0)) > 0}
    assert sum((r.monthly_cost or Decimal(0)) for r in est.resources) == est.monthly_total
    assert est.unsupported == {}  # every resource type we render is known to Infracost
    assert key.get_secret_value() not in est.model_dump_json()
    assert leftovers(run_id) == []


def test_invalid_key_is_a_readable_error_and_leaves_nothing():
    run_id = str(uuid.uuid4())
    fake = "ico-" + "0" * 32
    with pytest.raises(InfracostError) as exc:
        run_infracost(files_for("shop-data"), run_id, api_key=SecretStr(fake))
    assert exc.value.reason == "error" and "Invalid API Key" in str(exc.value)
    assert fake not in str(exc.value)
    assert leftovers(run_id) == []
