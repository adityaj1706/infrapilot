"""Task 18 acceptance: the orphaned-container sweep against real Docker and PostgreSQL.

Needs Docker, the sandbox image and PostgreSQL: `make test-acceptance`.

The sweep sees every labelled container on the machine. So that this test can
never remove anything it did not create (a dev worker's container, another
test's), its Docker client lists only containers carrying this test's own
extra label; everything else is the production sweep unchanged.
"""
from __future__ import annotations

import time
import uuid
from datetime import timedelta

import docker
import pytest
from sqlalchemy import text

from app.models.tables import Project, Run, User
from app.runs.cleanup import sweep
from app.sandbox.runner import CONTAINER_KWARGS, SANDBOX_IMAGE, container_labels

pytestmark = [pytest.mark.docker, pytest.mark.db]

runs = Run.__table__
STALE_AFTER = timedelta(seconds=60)
UNKNOWN_MAX_AGE = timedelta(seconds=3)  # stands in for the 1 h default


class ScopedClient:
    """A real Docker client whose container listing is narrowed to one test label."""

    def __init__(self, real: docker.DockerClient, label: str):
        self.real, self.label = real, label
        self.containers = self

    def list(self, *, filters: dict, **kw):
        wanted = [filters["label"], self.label]
        return self.real.containers.list(filters={**filters, "label": wanted}, **kw)

    def close(self):
        pass  # the test owns the real client


def new_run(engine, status: str, heartbeat_sql: str | None) -> uuid.UUID:
    """A committed run in its own project (one active run per project)."""
    with engine.begin() as conn:
        user_id = conn.execute(User.__table__.insert().values(name="u").returning(User.id)).scalar_one()
        project_id = conn.execute(Project.__table__.insert().values(user_id=user_id, name="p")
                                  .returning(Project.id)).scalar_one()
        heartbeat = text(heartbeat_sql) if heartbeat_sql else None
        # Test setup writes the state directly; no worker or transition is under test here.
        return conn.execute(runs.insert().values(
            project_id=project_id, prompt="p", status=status, heartbeat_at=heartbeat,
            locked_by="w" if heartbeat_sql else None,
        ).returning(runs.c.id)).scalar_one()


def test_sweep_removes_finished_stale_and_old_unknown_keeps_the_rest(committed_engine):
    client = docker.from_env()
    client.images.get(SANDBOX_IMAGE)
    scope = f"infrapilot.test={uuid.uuid4()}"
    key, value = scope.split("=")
    created: dict[str, str] = {}

    def make(name: str, run_id, start: bool = False):
        labels = {**container_labels(str(run_id) if run_id else None), key: value}
        c = client.containers.create(**{**CONTAINER_KWARGS, "entrypoint": ["sleep", "300"]}, labels=labels)
        if start:
            c.start()
        created[name] = c.id

    eng = committed_engine
    try:
        # Created first, then aged past UNKNOWN_MAX_AGE: its run is in no database we know.
        make("unknown_old", uuid.uuid4())
        time.sleep(UNKNOWN_MAX_AGE.total_seconds() + 2)
        make("finished", new_run(eng, "READY", None))
        make("published", new_run(eng, "PUBLISHED", None))
        # Running, as a killed worker's container would be: force-removed.
        make("stale", new_run(eng, "VALIDATING", "now() - interval '10 minutes'"), start=True)
        make("active", new_run(eng, "VALIDATING", "now()"), start=True)
        make("unknown_new", uuid.uuid4())
        make("unlabelled", None)  # the CLI's containers carry no run id

        removed = sweep(eng, stale_after=STALE_AFTER, unknown_max_age=UNKNOWN_MAX_AGE,
                        client_factory=lambda: ScopedClient(client, scope))

        left = {c.id for c in client.containers.list(all=True, filters={"label": scope})}
        names = {cid: name for name, cid in created.items()}
        assert sorted(names[r] for r in removed) == ["finished", "published", "stale", "unknown_old"]
        assert sorted(names[c] for c in left) == ["active", "unknown_new", "unlabelled"]

        # A second sweep changes nothing: the kept ones are still protected.
        assert sweep(eng, stale_after=STALE_AFTER, unknown_max_age=timedelta(hours=1),
                     client_factory=lambda: ScopedClient(client, scope)) == []
    finally:
        for c in client.containers.list(all=True, filters={"label": scope}):
            c.remove(force=True)
        client.close()
