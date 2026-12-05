"""Remove orphaned sandbox and cost containers.

A container is normally removed by the worker that created it (in a finally
block). One whose worker was killed stays behind. The worker sweeps on start
and every few minutes (app.runs.worker), removing a labelled container only
when the database says nobody can still be using it:

- its run is finished (READY or terminal), or
- its run is active but stale: no heartbeat, or one older than the stale
  threshold, so the worker that held it is dead (and another worker that
  recovers the run starts its own container), or
- its run is not in this database and the container is older than
  `unknown_max_age` (another database's run, e.g. a test session, gets that
  long to finish).

A container without a valid run_id label (e.g. the CLI's) is never touched.
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import docker
import docker.errors
import requests
from sqlalchemy import Engine, func, select

from app.integrations.infracost import LABEL_INFRACOST
from app.models.tables import Run
from app.runs.states import TERMINAL, RunStatus
from app.sandbox.runner import LABEL_RUN_ID, LABEL_SANDBOX

log = logging.getLogger(__name__)

runs = Run.__table__

FINISHED: frozenset[RunStatus] = TERMINAL | {RunStatus.READY}
DEFAULT_INTERVAL_S = 300.0
DEFAULT_UNKNOWN_MAX_AGE_S = 3600.0


@dataclass(frozen=True)
class RunState:
    status: RunStatus
    heartbeat_at: datetime | None


def container_run_id(labels: Mapping[str, str] | None) -> uuid.UUID | None:
    """The run of a sandbox or cost container, or None if it is not one of ours with a run id."""
    labels = labels or {}
    if labels.get(LABEL_SANDBOX) != "1" and labels.get(LABEL_INFRACOST) != "1":
        return None
    try:
        return uuid.UUID(labels.get(LABEL_RUN_ID, ""))
    except ValueError:
        return None


def removal_reason(
    labels: Mapping[str, str] | None,
    created: datetime,
    run: RunState | None,
    *,
    now: datetime,
    stale_after: timedelta,
    unknown_max_age: timedelta,
) -> str | None:
    """Why this container should be removed, or None to keep it. Pure: the clock is `now`.

    `run` is the database row for the container's run id, None if there is none.
    """
    # Clocks. `now` is the database's now(). The heartbeat rule compares it with
    # heartbeat_at, which the database also wrote, so it uses one clock only (the
    # same comparison as the worker's claim). Only the unknown-run rule mixes
    # clocks: Docker's creation time against the database's now(). Any skew between
    # them is seconds, irrelevant next to a 1-hour grace period.
    if container_run_id(labels) is None:
        return None
    if run is None:
        return "unknown run" if now - created > unknown_max_age else None
    if run.status in FINISHED:
        return f"run {run.status.value}"
    # Same rule as the worker's claim: strictly older than the threshold.
    if run.heartbeat_at is None or now - run.heartbeat_at > stale_after:
        return f"run {run.status.value} stale"
    return None


def sweep(
    engine: Engine,
    *,
    stale_after: timedelta,
    unknown_max_age: timedelta,
    client_factory: Callable[[], docker.DockerClient] = docker.from_env,
) -> list[str]:
    """Remove orphaned containers; return their ids. Docker down: warn and return []."""
    try:
        client = client_factory()
    except docker.errors.DockerException as exc:
        log.warning("container cleanup skipped, Docker unavailable: %s", exc)
        return []
    try:
        # List first, then read the runs. Every listed container was created
        # after its run was claimed, so the read below sees that claim's
        # heartbeat or something newer: a live run is never judged stale from
        # a reading older than its container.
        listed = client.containers.list(all=True, sparse=True, filters={"label": LABEL_RUN_ID})
        owned = {c: container_run_id(c.attrs.get("Labels")) for c in listed}
        ids = {r for r in owned.values() if r is not None}
        if not ids:
            return []
        with engine.connect() as conn:
            now = conn.scalar(select(func.now()))  # database clock, like the claim
            rows = conn.execute(
                select(runs.c.id, runs.c.status, runs.c.heartbeat_at).where(runs.c.id.in_(ids)))
            states = {r.id: RunState(RunStatus(r.status), r.heartbeat_at) for r in rows}
        removed = []
        for c, run_id in owned.items():
            if run_id is None:
                continue
            # Docker's clock; any skew against the database is small next to an hour.
            created = datetime.fromtimestamp(c.attrs.get("Created", 0), UTC)
            reason = removal_reason(c.attrs.get("Labels"), created, states.get(run_id), now=now,
                                    stale_after=stale_after, unknown_max_age=unknown_max_age)
            if reason is None:
                continue
            try:
                c.remove(force=True)
            except docker.errors.NotFound:
                continue  # its own worker removed it meanwhile
            except docker.errors.APIError as exc:
                log.warning("could not remove orphaned container %s: %s", c.id, exc)
                continue
            log.info("removed orphaned container %s (%s)", c.id[:12], reason,
                     extra={"run_id": run_id, "event": "container_removed"})
            removed.append(c.id)
        return removed
    except (docker.errors.DockerException, requests.exceptions.RequestException) as exc:
        log.warning("container cleanup skipped, Docker unavailable: %s", exc)
        return []
    finally:
        client.close()
