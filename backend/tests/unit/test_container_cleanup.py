"""Orphaned-container cleanup: the decision table (fake clock) and the sweep's
handling of Docker failures. No Docker, no database: both are fakes."""
from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

import docker.errors
import pytest

from app.runs import cleanup
from app.runs.cleanup import RunState, container_run_id, removal_reason
from app.runs.states import RunStatus
from app.runs.worker import Worker

S = RunStatus
NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
STALE = timedelta(seconds=180)
UNKNOWN = timedelta(hours=1)
RUN = str(uuid.uuid4())
SANDBOX = {"infrapilot.sandbox": "1", "infrapilot.run_id": RUN}
COST = {"infrapilot.infracost": "1", "infrapilot.run_id": RUN}


def decide(labels, run, created=NOW - timedelta(minutes=5)):
    return removal_reason(labels, created, run, now=NOW, stale_after=STALE, unknown_max_age=UNKNOWN)


def ago(**kw) -> datetime:
    return NOW - timedelta(**kw)


@pytest.mark.parametrize("status", [S.READY, S.PUBLISHED, S.REJECTED, S.FAILED, S.CANCELED])
@pytest.mark.parametrize("labels", [SANDBOX, COST], ids=["sandbox", "cost"])
def test_finished_run_container_is_removed(status, labels):
    # Even with a fresh heartbeat value left over: a finished run has no worker.
    assert decide(labels, RunState(status, NOW)) == f"run {status.value}"


@pytest.mark.parametrize("status", [S.QUEUED, S.PARSING, S.GENERATING, S.VALIDATING, S.REPAIRING,
                                    S.ESTIMATING, S.PUBLISHING])
def test_active_run_with_a_live_worker_is_kept(status):
    assert decide(SANDBOX, RunState(status, ago(seconds=5))) is None


@pytest.mark.parametrize(
    ("heartbeat", "remove"),
    [
        (ago(seconds=179), False),
        (ago(seconds=180), False),  # exactly at the threshold: the claim would not take it either
        (ago(seconds=181), True),
        (ago(hours=3), True),
        (None, True),  # nobody holds the run
    ],
    ids=["179s", "180s", "181s", "3h", "never"],
)
def test_active_run_is_removed_only_when_stale(heartbeat, remove):
    reason = decide(SANDBOX, RunState(S.VALIDATING, heartbeat))
    assert (reason == "run VALIDATING stale") if remove else reason is None


@pytest.mark.parametrize(
    ("created", "remove"),
    [(ago(minutes=59), False), (ago(hours=1), False), (ago(minutes=61), True), (ago(days=2), True)],
    ids=["59m", "60m", "61m", "2d"],
)
def test_unknown_run_is_kept_for_an_hour_then_removed(created, remove):
    reason = decide(SANDBOX, None, created=created)
    assert (reason == "unknown run") if remove else reason is None


@pytest.mark.parametrize(
    "labels",
    [
        None,
        {},
        {"infrapilot.sandbox": "1"},  # the CLI's containers: no run id
        {"infrapilot.sandbox": "1", "infrapilot.run_id": "not-a-uuid"},
        {"infrapilot.run_id": RUN},  # not a sandbox or cost container
        {"infrapilot.sandbox": "0", "infrapilot.run_id": RUN},
        {"com.example": "x", "infrapilot.run_id": RUN},
    ],
    ids=["no-labels", "empty", "cli", "bad-run-id", "run-id-only", "sandbox-0", "foreign"],
)
@pytest.mark.parametrize("run", [None, RunState(S.FAILED, None)], ids=["unknown", "finished"])
def test_containers_without_our_labels_are_never_touched(labels, run):
    assert decide(labels, run, created=ago(days=30)) is None
    assert container_run_id(labels) is None


# --- sweep: Docker failures ------------------------------------------------------


def test_sweep_warns_and_returns_when_docker_is_down(caplog):
    def down():
        raise docker.errors.DockerException("Error while fetching server API version")

    with caplog.at_level(logging.WARNING):
        assert cleanup.sweep(None, stale_after=STALE, unknown_max_age=UNKNOWN, client_factory=down) == []
    assert "Docker unavailable" in caplog.text


def test_sweep_warns_when_listing_fails(caplog):
    class Broken:
        closed = False

        class containers:  # noqa: N801 - mimics client.containers
            @staticmethod
            def list(**kw):
                raise docker.errors.APIError("500 Server Error")

        def close(self):
            Broken.closed = True

    with caplog.at_level(logging.WARNING):
        assert cleanup.sweep(None, stale_after=STALE, unknown_max_age=UNKNOWN, client_factory=Broken) == []
    assert "Docker unavailable" in caplog.text and Broken.closed


# --- worker scheduling (fake monotonic clock) --------------------------------------


def make_worker(calls, fail=False, interval=300.0):
    def sweep():
        calls.append(1)
        if fail:
            raise docker.errors.DockerException("daemon gone")

    return Worker(object(), parse=lambda *a: None, publish=lambda *a: None, cleanup=sweep,
                  cleanup_interval_s=interval)


def test_cleanup_runs_at_start_then_every_interval():
    calls: list[int] = []
    w = make_worker(calls)
    assert w.maybe_cleanup(1000.0) is True  # first loop iteration: on start
    assert w.maybe_cleanup(1001.0) is False
    assert w.maybe_cleanup(1299.9) is False
    assert w.maybe_cleanup(1300.0) is True
    assert w.maybe_cleanup(1300.1) is False
    assert len(calls) == 2


def test_cleanup_failure_is_logged_and_the_worker_carries_on(caplog):
    calls: list[int] = []
    w = make_worker(calls, fail=True)
    with caplog.at_level(logging.WARNING):
        assert w.maybe_cleanup(0.0) is True
    assert "container cleanup failed" in caplog.text
    assert w.maybe_cleanup(300.0) is True  # tried again on schedule
    assert len(calls) == 2


def test_no_cleanup_configured_never_runs():
    w = Worker(object(), parse=lambda *a: None, publish=lambda *a: None)
    assert w.maybe_cleanup(0.0) is False


def test_cleanup_interval_must_be_positive():
    with pytest.raises(ValueError):
        make_worker([], interval=0)
