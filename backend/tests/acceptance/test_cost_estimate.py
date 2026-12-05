"""Task 15 acceptance: with a key a run shows a real monthly cost; without one it
shows "Cost unavailable" and still reaches READY.

Needs Docker, both images, PostgreSQL and network: `make test-acceptance`.
Real sandbox, real Infracost, this session's own test database. The parser is
a stub returning the shop-data spec (a database, so the cost is not zero).
The priced case is skipped without INFRACOST_API_KEY (environment or .env).
"""
from __future__ import annotations

import functools
import json
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import insert, select

from app.api.main import create_app
from app.core.settings import Settings
from app.integrations.github import not_configured
from app.integrations.infracost import run_infracost
from app.models.seed import DEMO_USER_NAME
from app.models.tables import Project, Run, RunEvent, User
from app.runs.worker import Worker, make_estimate
from app.spec.models import InfraSpec

pytestmark = [pytest.mark.docker, pytest.mark.db]

SHOP_DATA = json.loads((Path(__file__).parents[1] / "fixtures" / "specs" / "shop-data.json").read_text())


def parse_shop_data(prompt: str) -> InfraSpec:
    return InfraSpec.model_validate(SHOP_DATA)


def configured_key() -> SecretStr | None:
    key = Settings(database_url=SecretStr("unused")).infracost_api_key
    return key if key is not None and key.get_secret_value().strip() else None


def run_to_ready(engine, estimate) -> tuple[dict, list[dict]]:
    """Queue one run, process it with the real sandbox, read it through the API."""
    with engine.begin() as conn:
        user_id = conn.execute(insert(User).values(name=DEMO_USER_NAME).returning(User.id)).scalar_one()
        project_id = conn.execute(insert(Project).values(user_id=user_id, name="cost")
                                  .returning(Project.id)).scalar_one()
        run_id = conn.execute(insert(Run).values(project_id=project_id, prompt="shop data")
                              .returning(Run.id)).scalar_one()
    Worker(engine, parse=parse_shop_data, estimate=estimate, publish=not_configured,
           worker_id=f"cost-{uuid.uuid4().hex[:6]}").run_once()
    with TestClient(create_app(engine)) as client:
        run = client.get(f"/api/runs/{run_id}").json()
    with engine.connect() as conn:
        costs = conn.scalars(select(RunEvent.payload).where(RunEvent.run_id == run_id,
                                                            RunEvent.type == "cost")).all()
    return run, costs


@pytest.mark.skipif(configured_key() is None, reason="INFRACOST_API_KEY not set")
def test_with_a_key_the_run_shows_a_real_monthly_cost(committed_engine):
    key = configured_key()
    assert key is not None
    estimate = make_estimate(Settings(database_url=SecretStr("unused"), infracost_api_key=key))
    assert isinstance(estimate, functools.partial) and estimate.func is run_infracost
    run, costs = run_to_ready(committed_engine, estimate)
    assert run["status"] == "READY", run["error"]
    cost = run["cost"]
    assert run["cost_source"] == "infracost" and cost["source"] == "infracost"
    assert Decimal(cost["monthly_total"]) > 0 and cost["currency"] == "USD"
    assert cost["resources"][0]["name"] == "aws_db_instance.orders"
    assert costs == [{"source": "infracost", "monthly_total": cost["monthly_total"],
                      "currency": "USD", "cached": False}]
    assert key.get_secret_value() not in json.dumps(run)
    print(f"\nshop-data: {cost['monthly_total']} {cost['currency']}/month")


def test_without_a_key_cost_is_unavailable_and_the_run_reaches_ready(committed_engine):
    estimate = make_estimate(Settings(database_url=SecretStr("unused"), infracost_api_key=SecretStr("")))
    assert estimate is None
    run, costs = run_to_ready(committed_engine, estimate)
    assert run["status"] == "READY" and run["error"] is None
    assert run["cost_source"] == "unavailable"
    assert run["cost"] == {"source": "unavailable", "reason": "no_api_key",
                           "message": "INFRACOST_API_KEY is not set"}
    assert costs == [run["cost"]]
