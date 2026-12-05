"""The worker: claims runs and drives them through the state machine.

    python -m app.runs.worker [--stale-after 180] [--heartbeat 10] [--idle 1]
                              [--cleanup-every 300] [--orphan-max-age 3600]

Claim: one transaction selects the oldest claimable run with
FOR UPDATE SKIP LOCKED (two workers never get the same row and never wait for
each other), then sets locked_by and heartbeat_at. A run is claimable when
it is in a state this worker handles and nobody holds a fresh heartbeat on
it; staleness uses the database clock, so worker clocks cannot disagree.

Lease check: every status change first locks the run row and checks that
this worker still holds it and the status is what it expects. A worker that
was paused, lost its run to recovery and woke up writes nothing.

One run at a time per worker process. The repair loop (VALIDATING, REPAIRING,
GENERATING) runs in this same process across several commits.

PARSING calls the LLM chosen by LLM_PROVIDER (see app.integrations.llm). With
LLM_PROVIDER=gemini and no LLM_API_KEY the worker refuses to start.
ESTIMATING runs Infracost when INFRACOST_API_KEY is set; without it every run
records "Cost unavailable" and still reaches READY.
PUBLISHING opens the pull request with GITHUB_TOKEN (app.integrations.github):
PUBLISHED on success, back to READY with the error otherwise. Without a token
the worker starts with one warning and every publish returns to READY with
"GitHub token not configured".

REPLAY_MODE=1 swaps the LLM, Infracost and GitHub for recorded responses and a
fake publisher (app.integrations.replay); the sandbox stays real. Each run gets a
`replay` event. The worker refuses to start if GITHUB_TOKEN is also set.

Container cleanup (app.runs.cleanup) runs on start and every --cleanup-every
seconds, between runs: it removes sandbox and cost containers whose run is
finished or stale, or unknown to this database and older than --orphan-max-age.
"""
from __future__ import annotations

import argparse
import functools
import logging
import os
import socket
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from time import monotonic
from typing import Any

from sqlalchemy import Connection, Engine, func, insert, or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.core.settings import Settings, get_settings
from app.integrations.github import GitHubPublisher, PublishFn, not_configured
from app.integrations.infracost import run_infracost
from app.integrations.llm import LLMConfigError, make_clients
from app.integrations.replay import (
    REPLAY_MESSAGE,
    make_replay_parse,
    replay_conflicts,
    replay_estimate,
    replay_publish,
)
from app.models.tables import Run, RunEvent
from app.runs import cleanup as container_cleanup
from app.runs.states import RunStatus, assert_transition, can_transition
from app.runs.steps import (
    HANDLERS,
    EstimateFn,
    Outcome,
    ParseFn,
    RunView,
    SandboxFn,
    StepContext,
    error,
)
from app.sandbox.runner import SANDBOX_TIMEOUT_S, run_sandbox
from app.spec.parser import parse_prompt_detailed

log = logging.getLogger("app.runs.worker")

S = RunStatus
runs = Run.__table__
events = RunEvent.__table__

# QUEUED plus every state with a handler (PUBLISHING included).
CLAIMABLE: frozenset[RunStatus] = frozenset({S.QUEUED, *HANDLERS})

# The only error classes allowed to move ESTIMATING to FAILED (see states.py).
SYSTEM_ERROR_CLASSES = frozenset({"worker_error", "too_many_recoveries"})

DEFAULT_STALE_AFTER_S = 180.0
DEFAULT_HEARTBEAT_S = 10.0
DEFAULT_IDLE_S = 1.0
DEFAULT_MAX_RECOVERIES = 3

CleanupFn = Callable[[], object]


def failure_target(status: RunStatus) -> RunStatus:
    """Where a system error sends a run: FAILED, except from PUBLISHING, which
    cannot fail (states.py) and goes back to READY with the error shown."""
    return S.FAILED if can_transition(status, S.FAILED) else S.READY


class LeaseLost(Exception):
    """This worker no longer holds the run (recovered by another worker, or changed)."""


@dataclass(frozen=True)
class Claimed:
    run_id: uuid.UUID
    status: RunStatus  # after the claim: PARSING for a new run, FAILED if over the recovery cap


def make_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


class Heartbeat:
    """Background thread that bumps heartbeat_at every `interval` seconds.

    It runs while the main thread is blocked (render, sandbox). If the update
    matches no row, the run was taken away: it sets `lost` and stops.
    """

    def __init__(self, engine: Engine, run_id: uuid.UUID, worker_id: str, interval: float):
        self.engine, self.run_id, self.worker_id, self.interval = engine, run_id, worker_id, interval
        self.lost = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name=f"heartbeat-{run_id}", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=self.interval + 5)

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    def beat(self) -> bool:
        with self.engine.begin() as conn:
            res = conn.execute(
                update(runs)
                .where(runs.c.id == self.run_id, runs.c.locked_by == self.worker_id)
                .values(heartbeat_at=func.now(), updated_at=func.now())
            )
        return res.rowcount == 1

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                if not self.beat():
                    self.lost = True
                    log.warning("heartbeat: lease lost", extra={"run_id": self.run_id})
                    return
            except SQLAlchemyError:
                # Keep trying: if the database stays down the run goes stale and is recovered.
                log.exception("heartbeat failed", extra={"run_id": self.run_id})


class Worker:
    def __init__(
        self,
        engine: Engine,
        *,
        parse: ParseFn,  # required: no default that could call a real LLM by accident
        publish: PublishFn,  # required: no default that could call GitHub by accident
        worker_id: str | None = None,
        sandbox: SandboxFn = run_sandbox,
        sandbox_timeout_s: int = SANDBOX_TIMEOUT_S,
        estimate: EstimateFn | None = None,  # None: cost unavailable (no key)
        stale_after_s: float = DEFAULT_STALE_AFTER_S,
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
        idle_s: float = DEFAULT_IDLE_S,
        max_recoveries: int = DEFAULT_MAX_RECOVERIES,
        cleanup: CleanupFn | None = None,  # None: no container cleanup (tests)
        cleanup_interval_s: float = container_cleanup.DEFAULT_INTERVAL_S,
        replay: bool = False,  # label each run as replayed (REPLAY_MODE)
    ):
        if min(stale_after_s, heartbeat_s, idle_s, cleanup_interval_s) <= 0 or max_recoveries < 0:
            raise ValueError("intervals must be positive and max_recoveries non-negative")
        # Leave room for two missed beats before another worker may take the run.
        if heartbeat_s * 3 > stale_after_s:
            raise ValueError("heartbeat interval must be at most a third of the stale threshold")
        self.engine = engine
        self.id = worker_id or make_worker_id()
        self.ctx = StepContext(parse=parse, sandbox=sandbox, sandbox_timeout_s=sandbox_timeout_s,
                               estimate=estimate, publish=publish)
        self.stale_after = timedelta(seconds=stale_after_s)
        self.heartbeat_s = heartbeat_s
        self.idle_s = idle_s
        self.max_recoveries = max_recoveries
        self.last_heartbeat: Heartbeat | None = None  # for tests
        self.cleanup = cleanup
        self.cleanup_interval_s = cleanup_interval_s
        self._next_cleanup: float | None = None  # monotonic; None: not yet run
        self.replay = replay

    # --- status changes (always inside a caller's transaction) -------------

    def _lock(self, conn: Connection, run_id: uuid.UUID, expected: RunStatus) -> Any:
        row = conn.execute(
            select(runs.c.status, runs.c.locked_by, runs.c.cancel_requested)
            .where(runs.c.id == run_id).with_for_update()
        ).one()
        if row.locked_by != self.id or row.status != expected:
            raise LeaseLost(f"expected {expected} held by {self.id}, found {row.status} held by "
                            f"{row.locked_by}")
        return row

    def _set_status(
        self, conn: Connection, run_id: uuid.UUID, src: RunStatus, dst: RunStatus,
        err: dict[str, str] | None = None,
    ) -> None:
        assert_transition(src, dst)
        if src == S.ESTIMATING and dst == S.FAILED and (err or {}).get("class") not in SYSTEM_ERROR_CLASSES:
            raise ValueError("ESTIMATING may fail only for a system error")
        values: dict[str, Any] = {"status": dst.value, "updated_at": func.now()}
        if err is not None:
            values["error"] = err
        if dst not in CLAIMABLE:  # READY or terminal: release the run
            values.update(locked_by=None, heartbeat_at=None)
        conn.execute(update(runs).where(runs.c.id == run_id).values(**values))
        payload: dict[str, Any] = {"from": src.value, "to": dst.value}
        if err is not None:
            payload["error"] = err
        conn.execute(insert(events).values(run_id=run_id, type="status", payload=payload))
        log.info("status %s -> %s", src, dst, extra={
            "run_id": run_id, "status": dst, "worker": self.id,
            "error_class": err["class"] if err else None,
        })

    # --- claim ---------------------------------------------------------------

    def claim(self) -> Claimed | None:
        with self.engine.begin() as conn:
            row = conn.execute(
                select(runs.c.id, runs.c.status, runs.c.locked_by, runs.c.heartbeat_at)
                .where(
                    runs.c.status.in_([s.value for s in CLAIMABLE]),
                    or_(runs.c.heartbeat_at.is_(None),
                        runs.c.heartbeat_at < func.now() - self.stale_after),
                )
                .order_by(runs.c.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            ).first()
            if row is None:
                return None
            status = S(row.status)
            conn.execute(update(runs).where(runs.c.id == row.id).values(
                locked_by=self.id, heartbeat_at=func.now(), updated_at=func.now()))

            # Held before (heartbeat set) but stale: its worker died or hung.
            if row.heartbeat_at is not None:
                done = conn.scalar(select(func.count()).select_from(events).where(
                    events.c.run_id == row.id, events.c.type == "recovered"))
                if done >= self.max_recoveries:
                    err = error(status, "too_many_recoveries",
                                f"run was recovered {done} times and went stale again")
                    target = failure_target(status)
                    self._set_status(conn, row.id, status, target, err)
                    return Claimed(row.id, target)
                conn.execute(insert(events).values(run_id=row.id, type="recovered", payload={
                    "status": status.value, "previous_worker": row.locked_by, "worker": self.id,
                    "recovery": done + 1,
                }))
                log.warning("recovered stale run", extra={
                    "run_id": row.id, "status": status, "worker": self.id, "event": "recovered"})

            # A run is never held in QUEUED, so QUEUED needs no FAILED exit.
            if status == S.QUEUED:
                self._set_status(conn, row.id, S.QUEUED, S.PARSING)
                if self.replay:  # same transaction: no replayed run exists without its label
                    conn.execute(insert(events).values(run_id=row.id, type="replay",
                                                       payload={"message": REPLAY_MESSAGE}))
                status = S.PARSING
            return Claimed(row.id, status)

    # --- processing ------------------------------------------------------------

    def _load(self, run_id: uuid.UUID) -> RunView:
        with self.engine.connect() as conn:
            r = conn.execute(select(
                runs.c.id, runs.c.status, runs.c.prompt, runs.c.spec, runs.c.attempt_count,
            ).where(runs.c.id == run_id)).one()
        return RunView(id=r.id, status=S(r.status), prompt=r.prompt, spec=r.spec,
                       attempt_count=r.attempt_count)

    def _cancel_if_requested(self, run_id: uuid.UUID, status: RunStatus) -> bool:
        with self.engine.begin() as conn:
            row = self._lock(conn, run_id, status)
            # PUBLISHING cannot be canceled (the API refuses; states.py forbids it).
            if row.cancel_requested and can_transition(status, S.CANCELED):
                self._set_status(conn, run_id, status, S.CANCELED)
                return True
        return False

    def _commit(self, run_id: uuid.UUID, src: RunStatus, outcome: Outcome) -> RunStatus:
        """Write the step's results and the next status in one transaction."""
        with self.engine.begin() as conn:
            row = self._lock(conn, run_id, src)
            # Re-checked under the row lock: a cancel that arrived while the step
            # ran wins, and the step's results are discarded.
            if row.cancel_requested and can_transition(src, S.CANCELED):
                self._set_status(conn, run_id, src, S.CANCELED)
                return S.CANCELED
            if outcome.write is not None:
                outcome.write(conn)
            self._set_status(conn, run_id, src, outcome.next_status, outcome.error)
        return outcome.next_status

    def _step(self, run_id: uuid.UUID, status: RunStatus) -> Outcome:
        run = self._load(run_id)
        try:
            return HANDLERS[status](self.ctx, self.engine, run)
        except SQLAlchemyError:
            raise  # a database problem: leave the run to go stale and be recovered
        except Exception as exc:
            log.exception("step failed", extra={"run_id": run_id, "status": status})
            return Outcome(failure_target(status),
                           error=error(status, "worker_error", f"{type(exc).__name__}: {exc}"))

    def process(self, claimed: Claimed) -> None:
        run_id, status = claimed.run_id, claimed.status
        if status not in HANDLERS:
            return
        hb = Heartbeat(self.engine, run_id, self.id, self.heartbeat_s)
        self.last_heartbeat = hb
        hb.start()
        try:
            while status in HANDLERS:
                if self._cancel_if_requested(run_id, status):
                    return
                outcome = self._step(run_id, status)
                if hb.lost:
                    raise LeaseLost("heartbeat lost the lease during the step")
                status = self._commit(run_id, status, outcome)
        except LeaseLost as exc:
            log.warning("abandoning run: %s", exc, extra={"run_id": run_id, "status": status})
        except SQLAlchemyError:
            log.exception("database error; run left for recovery",
                          extra={"run_id": run_id, "status": status})
        finally:
            hb.stop()

    def run_once(self) -> bool:
        """Claim and process one run. False if nothing was claimable."""
        claimed = self.claim()
        if claimed is None:
            return False
        self.process(claimed)
        return True

    def maybe_cleanup(self, now: float) -> bool:
        """Run the container cleanup if it is due at monotonic time `now`. True if it ran.

        A failure is logged and never stops the worker: cleanup is housekeeping.
        """
        if self.cleanup is None or (self._next_cleanup is not None and now < self._next_cleanup):
            return False
        self._next_cleanup = now + self.cleanup_interval_s
        try:
            self.cleanup()
        except Exception:  # noqa: BLE001 - logged with its traceback; the worker carries on
            log.warning("container cleanup failed", exc_info=True, extra={"worker": self.id})
        return True

    def run_forever(self, stop: threading.Event) -> None:
        log.info("worker started", extra={"worker": self.id})
        while not stop.is_set():
            self.maybe_cleanup(monotonic())
            try:
                worked = self.run_once()
            except SQLAlchemyError:
                log.exception("claim failed", extra={"worker": self.id})
                worked = False
            if not worked:
                stop.wait(self.idle_s)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.runs.worker", description="Run the InfraPilot worker.")
    p.add_argument("--stale-after", type=float, default=DEFAULT_STALE_AFTER_S,
                   help="seconds without a heartbeat before a run may be recovered (default 180)")
    p.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_S,
                   help="seconds between heartbeats (default 10)")
    p.add_argument("--idle", type=float, default=DEFAULT_IDLE_S,
                   help="seconds to wait when nothing is claimable (default 1)")
    p.add_argument("--max-recoveries", type=int, default=DEFAULT_MAX_RECOVERIES,
                   help="recoveries before a run is failed (default 3)")
    p.add_argument("--cleanup-every", type=float, default=container_cleanup.DEFAULT_INTERVAL_S,
                   help="seconds between orphaned-container sweeps (default 300)")
    p.add_argument("--orphan-max-age", type=float, default=container_cleanup.DEFAULT_UNKNOWN_MAX_AGE_S,
                   help="seconds before a container whose run is not in this database is removed "
                        "(default 3600)")
    return p


def make_parse(settings: Settings) -> ParseFn:
    """The real parser bound to the configured client. Raises LLMConfigError."""
    client, fallback = make_clients(settings)
    return functools.partial(parse_prompt_detailed, client=client, fallback=fallback,
                             deadline_s=settings.llm_deadline_s)


def make_estimate(settings: Settings) -> EstimateFn | None:
    """Infracost bound to the key, or None when no key is configured."""
    key = settings.infracost_api_key
    if key is None or not key.get_secret_value().strip():
        return None
    return functools.partial(run_infracost, api_key=key)


def make_publish(settings: Settings) -> PublishFn | None:
    """The GitHub publisher bound to the token, or None when no token is configured."""
    token = settings.github_token
    if token is None or not token.get_secret_value().strip():
        return None
    return GitHubPublisher(token)


def main(argv: list[str] | None = None) -> int:
    from app.core.db import make_engine
    from app.core.logging import configure_logging

    args = build_parser().parse_args(argv)
    configure_logging()
    settings = get_settings()
    estimate: EstimateFn | None
    publish: PublishFn | None
    if settings.replay_mode:
        if conflicts := replay_conflicts(settings):
            log.error("cannot start: REPLAY_MODE=1 with %s set; unset it (e.g. %s=) so a replayed "
                      "run can never publish for real", ", ".join(conflicts), conflicts[0])
            return 2
        log.warning("REPLAY MODE: recorded LLM and Infracost responses, fake pull requests; "
                    "LLM_PROVIDER and INFRACOST_API_KEY are ignored")
        parse, estimate, publish = (make_replay_parse(settings.llm_deadline_s), replay_estimate,
                                    replay_publish)
    else:
        try:
            parse = make_parse(settings)
        except LLMConfigError as exc:
            log.error("cannot start: %s", exc)
            return 2
        estimate = make_estimate(settings)
        if estimate is None:
            log.warning("INFRACOST_API_KEY not set: runs will show \"Cost unavailable\"")
        publish = make_publish(settings)
        if publish is None:
            log.warning("GITHUB_TOKEN not set: approved runs return to READY with "
                        "\"GitHub token not configured\"")
            publish = not_configured
    engine = make_engine()
    try:
        sweep = functools.partial(
            container_cleanup.sweep, engine, stale_after=timedelta(seconds=args.stale_after),
            unknown_max_age=timedelta(seconds=args.orphan_max_age))
        worker = Worker(engine, parse=parse, estimate=estimate, publish=publish,
                        stale_after_s=args.stale_after, heartbeat_s=args.heartbeat, idle_s=args.idle,
                        max_recoveries=args.max_recoveries, cleanup=sweep,
                        cleanup_interval_s=args.cleanup_every, replay=settings.replay_mode)
        worker.run_forever(threading.Event())
    except ValueError as exc:
        log.error("bad configuration: %s", exc)
        return 2
    except KeyboardInterrupt:
        log.info("interrupted; any held run will be recovered after the stale threshold")
        return 130
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
