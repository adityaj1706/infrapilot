"""Task 7 acceptance: kill the worker mid-run, restart, the run finishes exactly once.

Needs Docker, the sandbox image and PostgreSQL: `make test-acceptance`.
Real worker processes, real sandbox, this session's own test database.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import docker
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import Artifact, Run, RunAttempt, RunEvent
from app.runs.enqueue import enqueue
from app.runs.steps import parse_stub
from app.sandbox.runner import LABEL_RUN_ID, SANDBOX_IMAGE
from app.terraform.renderer import render

pytestmark = [pytest.mark.docker, pytest.mark.db]

BACKEND = Path(__file__).parents[2]


def wait_for(predicate, timeout_s: float, what: str, logs: list[Path]):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    dump = "\n".join(f"--- {p.name} ---\n{p.read_text()[-4000:]}" for p in logs if p.exists())
    pytest.fail(f"timed out after {timeout_s}s waiting for {what}\n{dump}")


def start_worker(db_url, log: Path, *args: str) -> subprocess.Popen:
    # The fake LLM returns DEMO_SPEC: no API key, no network, and a known spec to check.
    # An empty Infracost key (the environment wins over .env) keeps ESTIMATING offline.
    env = {**os.environ, "DATABASE_URL": db_url.render_as_string(hide_password=False),
           "LLM_PROVIDER": "fake", "INFRACOST_API_KEY": ""}
    return subprocess.Popen(  # noqa: S603 - fixed argv, test only
        [sys.executable, "-m", "app.runs.worker", *args],
        cwd=BACKEND, env=env, stdout=log.open("w"), stderr=subprocess.STDOUT,
    )


def test_killed_worker_run_finishes_exactly_once(committed_engine, db_url, tmp_path):
    client = docker.from_env()
    client.images.get(SANDBOX_IMAGE)  # fails early with a clear error if `make sandbox` was not run
    eng = committed_engine
    with Session(eng) as s, s.begin():
        run_id = enqueue(s, "a private bucket for assets").id
    label = f"{LABEL_RUN_ID}={run_id}"

    def status():
        with eng.connect() as c:
            return c.scalar(select(Run.status).where(Run.id == run_id))

    def run_containers():
        return client.containers.list(all=True, filters={"label": label})

    log_a, log_b = tmp_path / "worker-a.log", tmp_path / "worker-b.log"
    a = start_worker(db_url, log_a)
    b = None
    try:
        # Kill while the sandbox container for this run exists: mid-VALIDATING.
        wait_for(lambda: status() == "VALIDATING" and run_containers(), 90, "VALIDATING", [log_a])
        a.kill()
        a.wait(10)
        orphans = run_containers()
        assert orphans, "the killed worker's sandbox container should still exist"
        assert all(c.labels.get("infrapilot.sandbox") == "1" for c in orphans)

        orphan_ids = {c.id for c in orphans}

        # --cleanup-every 1: worker B sweeps between its loops. It must keep A's
        # container while B holds the run, and remove it once the run is finished.
        b = start_worker(db_url, log_b, "--stale-after", "3", "--heartbeat", "1", "--idle", "0.5",
                         "--cleanup-every", "1")
        wait_for(lambda: status() in ("READY", "FAILED", "CANCELED"), 240, "a final state",
                 [log_a, log_b])
        time.sleep(2)  # give a wrongly duplicated step time to show up
        wait_for(lambda: not orphan_ids & {c.id for c in run_containers()}, 30,
                 "the killed worker's container to be removed", [log_b])
        assert "removed orphaned container" in log_b.read_text()
    finally:
        for p in (a, b):
            if p and p.poll() is None:
                p.kill()
                p.wait(10)
        # Remove only containers started for this test's run.
        for c in run_containers():
            c.remove(force=True)
        client.close()

    assert status() == "READY", log_b.read_text()[-4000:]
    with eng.connect() as c:
        evs = c.execute(select(RunEvent.type, RunEvent.payload).where(RunEvent.run_id == run_id)
                        .order_by(RunEvent.id)).all()
        attempts = c.execute(select(RunAttempt).where(RunAttempt.run_id == run_id)).all()
        paths = c.scalars(select(Artifact.path).where(Artifact.run_id == run_id)).all()
        run = c.execute(select(Run).where(Run.id == run_id)).one()

    def describe(t: str, p: dict) -> tuple:
        if t == "status":
            return (p["from"], p["to"])
        if t == "parsed":
            return (t, p["buckets"])
        if t == "cost":
            return (t, p["source"])
        return (t, p["status"])

    seq = [describe(t, p) for t, p in evs]
    assert seq == [
        ("created", "QUEUED"), ("QUEUED", "PARSING"), ("parsed", len(parse_stub("").buckets)),
        ("PARSING", "GENERATING"), ("GENERATING", "VALIDATING"),
        ("recovered", "VALIDATING"),
        ("VALIDATING", "ESTIMATING"), ("cost", "unavailable"), ("ESTIMATING", "READY"),
    ]
    assert len(attempts) == 1 and attempts[0].attempt_no == 1 and attempts[0].tool_results
    assert sorted(paths) == sorted(render(parse_stub("")))  # no duplicates, nothing missing
    assert run.locked_by is None and run.error is None and run.cost_source == "unavailable"
    print("\n".join(f"{t}: {p}" for t, p in evs))
