"""One function per working state: read the run, do one job, return an Outcome.

A handler never commits. It does its slow work (render, sandbox) outside any
transaction and returns the next status plus a `write` function. The worker
runs `write`, the status change and the run_events row in ONE transaction, so
a crash before that commit leaves no trace and the state can simply run again.
Every write is also an upsert or an overwrite keyed on (run_id, attempt_no)
and (run_id, attempt_no, path), so running it twice never duplicates rows.
"""
from __future__ import annotations

import hashlib
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import docker.errors
import requests
from pydantic import ValidationError
from sqlalchemy import Connection, Engine, delete, func, select, update
from sqlalchemy import insert as plain_insert
from sqlalchemy.dialects.postgresql import insert

from app.findings.models import Finding
from app.findings.normalise import NormaliseError, findings_from_result
from app.findings.repair import auto_fixable, mark_stopped, plan_repair, stop_reason
from app.findings.rules import classify_for_spec
from app.integrations.github import (
    PublishError,
    PublishFn,
    PublishRequest,
    branch_name,
    project_folder,
)
from app.integrations.infracost import (
    INFRACOST_VERSION,
    CostEstimate,
    CostUnavailable,
    InfracostError,
    files_hash,
)
from app.models.tables import Artifact, Project, Run, RunAttempt, RunEvent
from app.runs.approval import Approval
from app.runs.pr_description import PublishRun, build_pr_description
from app.runs.readme import render_readme
from app.runs.states import MAX_REPAIR_ATTEMPTS, RunStatus
from app.sandbox import outcome as sandbox_outcome
from app.sandbox.runner import SandboxError, SandboxResult
from app.spec.models import InfraSpec, resolve_pointer
from app.spec.parser import LLMInvalidOutput, LLMUnavailable, Parsed
from app.spec.secrets import find_secret, secret_message
from app.terraform.renderer import render

log = logging.getLogger(__name__)

S = RunStatus
runs = Run.__table__
events = RunEvent.__table__
attempts = RunAttempt.__table__
artifacts = Artifact.__table__
projects = Project.__table__

MAX_ERROR_MESSAGE = 2000

# The real parser returns Parsed (spec plus the model that answered); test
# stubs may return a bare InfraSpec, recorded with no model.
ParseFn = Callable[[str], "InfraSpec | Parsed"]
SandboxFn = Callable[[dict[str, str], int, str], SandboxResult]
# (files, run_id) -> estimate; raises InfracostError. None: no key configured.
EstimateFn = Callable[[dict[str, str], str], CostEstimate]

# A cached estimate is reused for identical files for this long; prices change rarely.
COST_CACHE_TTL = timedelta(hours=24)

# A fixed spec for tests and LLM_PROVIDER=fake: one private bucket and no NAT
# gateway, so it renders and validates quickly and offline.
DEMO_SPEC: dict[str, Any] = {
    "name": "demo",
    "region": "us-east-1",
    "environment": "dev",
    "network": {"nat_gateway": "none"},
    "buckets": [{"name": "assets"}],
}


SUPPORTED_SUMMARY = ("Supported: ECS Fargate services, one PostgreSQL database and "
                     "S3 buckets (AWS).")


def parse_stub(prompt: str) -> InfraSpec:
    """Fixed parser for tests: ignores the prompt and returns DEMO_SPEC."""
    return InfraSpec.model_validate(DEMO_SPEC)


@dataclass(frozen=True)
class RunView:
    """The run columns a handler may read."""

    id: uuid.UUID
    status: RunStatus
    prompt: str
    spec: dict[str, Any] | None
    attempt_count: int


@dataclass(frozen=True)
class StepContext:
    parse: ParseFn
    sandbox: SandboxFn
    sandbox_timeout_s: int
    estimate: EstimateFn | None = None
    # The Worker requires it; None only in unit tests that never reach PUBLISHING.
    publish: PublishFn | None = None
    clock: Callable[[], float] = time.monotonic  # for duration_ms only


@dataclass
class Outcome:
    next_status: RunStatus
    write: Callable[[Connection], None] | None = None
    error: dict[str, str] | None = field(default=None)


def error(state: RunStatus, cls: str, message: str) -> dict[str, str]:
    return {"state": state.value, "class": cls, "message": message[:MAX_ERROR_MESSAGE]}


def _set_run(conn: Connection, run_id: uuid.UUID, **values: Any) -> None:
    # Core UPDATE: set updated_at ourselves rather than rely on the ORM's onupdate.
    conn.execute(update(runs).where(runs.c.id == run_id).values(**values, updated_at=func.now()))


def parsing(ctx: StepContext, engine: Engine, run: RunView) -> Outcome:
    # Defence in depth: the API and enqueue already refuse these, but a run can be
    # stored another way (or before the check existed). Never send it to the LLM.
    if (kind := find_secret(run.prompt)) is not None:
        return Outcome(S.REJECTED, error=error(S.PARSING, "possible_secret", secret_message(kind)))
    try:
        result = ctx.parse(run.prompt)
    except LLMUnavailable as exc:
        return Outcome(S.FAILED, error=error(S.PARSING, "llm_unavailable", str(exc)))
    except LLMInvalidOutput as exc:
        return Outcome(S.FAILED, error=error(S.PARSING, "llm_invalid_output", str(exc)))
    if isinstance(result, Parsed):
        spec, model, fallback = result.spec, result.model, result.fallback
    else:
        spec, model, fallback = result, None, False
    data = spec.model_dump(mode="json")
    summary = {
        "services": len(spec.services), "databases": len(spec.databases), "buckets": len(spec.buckets),
        "assumptions": len(spec.assumptions), "unsupported": len(spec.unsupported),
        "model": model, "fallback": fallback,
    }

    def write(c: Connection) -> None:
        # Stored on REJECTED too, so the unsupported reasons can be shown.
        _set_run(c, run.id, spec=data, explicit_paths=list(spec.explicit))
        c.execute(plain_insert(events).values(run_id=run.id, type="parsed", payload=summary))

    if not spec.has_components:
        reasons = "; ".join(f"{u.request}: {u.reason}" for u in spec.unsupported)
        message = f"Nothing in the request is supported ({reasons or 'no components found'}). " \
                  f"{SUPPORTED_SUMMARY}"
        return Outcome(S.REJECTED, write, error(S.PARSING, "unsupported", message))
    return Outcome(S.GENERATING, write)


def generating(ctx: StepContext, engine: Engine, run: RunView) -> Outcome:
    if run.spec is None:
        raise RuntimeError("run has no spec in GENERATING")
    spec = InfraSpec.model_validate(run.spec)
    files = render(spec)
    # A fresh GENERATING renders the next attempt; a repair reaches here with
    # run.spec already patched (REPAIRING set it), so each repair is one more
    # attempt. attempt_count only advances in the committing transaction, so a
    # crashed-and-rerun GENERATING recomputes the same number.
    next_attempt = run.attempt_count + 1

    def write(c: Connection) -> None:
        stmt = insert(attempts).values(
            run_id=run.id, attempt_no=next_attempt, spec=run.spec, spec_hash=spec.spec_hash()
        )
        # A re-render replaces the attempt's spec and clears any stale tool results.
        c.execute(stmt.on_conflict_do_update(
            index_elements=["run_id", "attempt_no"],
            set_={"spec": stmt.excluded.spec, "spec_hash": stmt.excluded.spec_hash,
                  "tool_results": None, "findings": [], "duration_ms": None},
        ))
        for path, content in files.items():
            stmt = insert(artifacts).values(
                run_id=run.id, attempt_no=next_attempt, path=path, content=content,
                sha256=hashlib.sha256(content.encode()).hexdigest(),
            )
            c.execute(stmt.on_conflict_do_update(
                index_elements=["run_id", "attempt_no", "path"],
                set_={"content": stmt.excluded.content, "sha256": stmt.excluded.sha256},
            ))
        # Files an earlier render produced but this one does not.
        c.execute(delete(artifacts).where(
            artifacts.c.run_id == run.id, artifacts.c.attempt_no == next_attempt,
            artifacts.c.path.not_in(list(files)),
        ))
        _set_run(c, run.id, attempt_count=next_attempt)

    return Outcome(S.VALIDATING, write)


def _stored_files(engine: Engine, run: RunView) -> dict[str, str]:
    """The current attempt's files, exactly as stored (not a fresh render)."""
    with engine.connect() as conn:  # a short read, finished before any container starts
        rows = conn.execute(select(artifacts.c.path, artifacts.c.content).where(
            artifacts.c.run_id == run.id, artifacts.c.attempt_no == run.attempt_count,
        )).all()
    if not rows:
        raise RuntimeError(f"no artifacts for attempt {run.attempt_count}")
    return {r.path: r.content for r in rows}


def validating(ctx: StepContext, engine: Engine, run: RunView) -> Outcome:
    files = _stored_files(engine, run)

    started = ctx.clock()
    result: SandboxResult | None = None
    err: dict[str, str] | None = None
    try:
        result = ctx.sandbox(files, ctx.sandbox_timeout_s, str(run.id))
    except SandboxError as exc:
        err = error(S.VALIDATING, "sandbox_error", str(exc))
    except (docker.errors.DockerException, requests.exceptions.RequestException) as exc:
        err = error(S.VALIDATING, "sandbox_unavailable", f"{type(exc).__name__}: {exc}")
    duration_ms = int((ctx.clock() - started) * 1000)
    if result is not None and (failure := sandbox_outcome.failure(result)):
        err = error(S.VALIDATING, *failure)
    finding_objs: list[Finding] = []
    if result is not None:
        try:
            finding_objs = findings_from_result(result)
            if run.spec is not None:  # e.g. a public prod load balancer without a WAF
                finding_objs = classify_for_spec(InfraSpec.model_validate(run.spec), finding_objs)
        except NormaliseError as exc:
            # An unreadable report could hide findings: never treat it as clean.
            err = err or error(S.VALIDATING, "sandbox_error", f"tool report unreadable: {exc}")
    findings = [f.model_dump(mode="json") for f in finding_objs]
    tool_results = result.model_dump(mode="json", by_alias=True) if result else None
    attempt_no = run.attempt_count

    # Any auto_fix finding goes through REPAIRING, even at the attempt cap:
    # REPAIRING is the one place that applies the user lock (a locked finding
    # becomes needs_user) and decides whether to stop, so the stored findings
    # of every attempt that had one are classified the same way. The gate is
    # auto_fix, not models.fixable: llm_fix has no P0 repairer, so a run with
    # only llm_fix (or clean) goes straight to ESTIMATING (blueprint 5).
    if err:
        next_status = S.FAILED
    elif auto_fixable(finding_objs):
        next_status = S.REPAIRING
    else:
        next_status = S.ESTIMATING

    def write(c: Connection) -> None:
        # Kept on failure too, so the failed attempt can be inspected.
        c.execute(update(attempts).where(
            attempts.c.run_id == run.id, attempts.c.attempt_no == attempt_no,
        ).values(tool_results=tool_results, findings=findings, duration_ms=duration_ms))

    return Outcome(next_status, write, err)


def _patch_event(spec_data: dict[str, Any], attempt_no: int, patch: Any, applied: bool,
                 why: str | None = None) -> dict[str, Any]:
    """One `repair` event payload: what the rule changed, or why it was refused.

    `from` is the value in the pre-patch spec, so the timeline reads
    `encryption: false -> true` (blueprint 11 / Task 14).
    """
    payload: dict[str, Any] = {
        "attempt": attempt_no, "path": patch.path, "from": resolve_pointer(spec_data, patch.path),
        "to": patch.value, "by": patch.by, "finding": patch.finding, "applied": applied,
    }
    if why is not None:
        payload["why"] = why
    return payload


def repairing(ctx: StepContext, engine: Engine, run: RunView) -> Outcome:
    if run.spec is None:
        raise RuntimeError("run has no spec in REPAIRING")
    spec = InfraSpec.model_validate(run.spec)
    attempt_no = run.attempt_count
    with engine.connect() as conn:
        rows = conn.execute(select(
            attempts.c.attempt_no, attempts.c.findings, attempts.c.spec_hash,
        ).where(attempts.c.run_id == run.id)).all()
    by_no = {r.attempt_no: r for r in rows}
    if attempt_no not in by_no:
        raise RuntimeError(f"no attempt {attempt_no} to repair")
    cur = [Finding.model_validate(f) for f in by_no[attempt_no].findings]
    prev_row = by_no.get(attempt_no - 1)
    prev = [Finding.model_validate(f) for f in prev_row.findings] if prev_row else None
    seen = {r.spec_hash for r in rows}

    plan = plan_repair(spec, cur)
    new_hash = plan.spec.spec_hash()
    # prev was stored by the previous REPAIRING, after its plan_repair; compare it
    # with this plan's findings so a locked finding is needs_user on both sides.
    reason = stop_reason(attempt_no=attempt_no, max_attempts=MAX_REPAIR_ATTEMPTS,
                         prev_findings=prev, cur_findings=plan.findings, applied=plan.applied,
                         new_hash=new_hash, seen_hashes=frozenset(seen))
    go = reason is None

    locked = [r for r in plan.rejected if r.why == "locked_by_user"]
    spec_data = run.spec
    # A refused-by-lock finding becomes a user decision whether we go on or stop.
    # Applied patches are recorded only when we commit the repair (go); if we
    # stop, they are abandoned and must not appear as if they changed the spec.
    events_payloads: list[dict[str, Any]] = [
        _patch_event(spec_data, attempt_no, r.patch, applied=False, why=r.why) for r in locked
    ]
    if go:
        events_payloads = [
            _patch_event(spec_data, attempt_no, p, applied=True) for p in plan.applied
        ] + events_payloads
    # On a stop, the auto_fix findings left open become the user's decision.
    final = plan.findings if reason is None else mark_stopped(plan.findings, reason)
    stored_findings = [f.model_dump(mode="json") for f in final]
    stored_patches = list(events_payloads)  # same records, kept on the attempt row
    next_status = S.GENERATING if go else S.ESTIMATING

    def write(c: Connection) -> None:
        c.execute(update(attempts).where(
            attempts.c.run_id == run.id, attempts.c.attempt_no == attempt_no,
        ).values(findings=stored_findings, patches=stored_patches))
        for payload in events_payloads:
            c.execute(plain_insert(events).values(run_id=run.id, type="repair", payload=payload))
        if reason is not None:  # why the loop ended, for the timeline
            c.execute(plain_insert(events).values(
                run_id=run.id, type="repair_stopped", payload={"attempt": attempt_no, "reason": reason}))
        if go:
            _set_run(c, run.id, spec=plan.spec.model_dump(mode="json"))

    return Outcome(next_status, write)


def _cached_estimate(engine: Engine, fhash: str, now: datetime) -> CostEstimate | None:
    """A recent estimate of the same files by the same CLI version, from any run."""
    with engine.connect() as conn:
        found = conn.scalar(
            select(runs.c.cost).where(
                runs.c.cost_source == "infracost",
                runs.c.cost["files_hash"].astext == fhash,
                runs.c.cost["infracost_version"].astext == INFRACOST_VERSION,
            ).order_by(runs.c.updated_at.desc()).limit(1)
        )
    if found is None:
        return None
    try:
        estimate = CostEstimate.model_validate(found)
    except ValidationError:  # stored by an older shape: price again instead
        return None
    return estimate if now - estimate.estimated_at < COST_CACHE_TTL else None


def estimating(ctx: StepContext, engine: Engine, run: RunView) -> Outcome:
    """Price the final attempt's files. Never fails the run: any problem with the
    cost tool is recorded as "unavailable" and the run goes on to READY."""
    files = _stored_files(engine, run)
    cost: CostEstimate | CostUnavailable
    cached = False
    if (hit := _cached_estimate(engine, files_hash(files), datetime.now(UTC))) is not None:
        cost, cached = hit, True
    elif ctx.estimate is None:
        cost = CostUnavailable(reason="no_api_key", message="INFRACOST_API_KEY is not set")
    else:
        try:
            cost = ctx.estimate(files, str(run.id))
        except InfracostError as exc:
            cost = CostUnavailable(reason=exc.reason, message=str(exc))
        except (docker.errors.DockerException, requests.exceptions.RequestException) as exc:
            # e.g. the image was never built (make infracost) or the daemon is down.
            cost = CostUnavailable(reason="error", message=f"{type(exc).__name__}: {exc}"[:500])

    if isinstance(cost, CostEstimate):
        payload: dict[str, Any] = {"source": cost.source, "monthly_total": str(cost.monthly_total),
                                   "currency": cost.currency, "cached": cached}
    else:
        payload = {"source": cost.source, "reason": cost.reason, "message": cost.message}
        # No key is a setting the worker already warned about at startup, not a failure.
        level = logging.INFO if cost.reason == "no_api_key" else logging.WARNING
        log.log(level, "cost unavailable: %s", cost.reason, extra={"run_id": run.id, "status": S.ESTIMATING})
    data = cost.model_dump(mode="json")

    def write(c: Connection) -> None:
        _set_run(c, run.id, cost=data, cost_source=cost.source)
        c.execute(plain_insert(events).values(run_id=run.id, type="cost", payload=payload))

    return Outcome(S.READY, write)


def _publish_failed(run_id: uuid.UUID, cls: str, message: str) -> Outcome:
    """Back to READY with the error shown; the stored acceptances stay, so the
    user can fix the cause (token, repository) and approve again."""
    def write(c: Connection) -> None:
        c.execute(plain_insert(events).values(run_id=run_id, type="publish_failed",
                                              payload={"class": cls, "message": message}))

    return Outcome(S.READY, write, error(S.PUBLISHING, cls, message))


def publishing(ctx: StepContext, engine: Engine, run: RunView) -> Outcome:
    """One commit on the run's branch and a pull request (app.integrations.github).

    Safe to rerun after a crash: the publisher reuses the branch, skips the
    commit when the branch already holds the same files, and reuses the open
    PR. The PR fields are written in the same transaction as PUBLISHED.
    """
    if ctx.publish is None:
        raise RuntimeError("no publisher configured")
    with engine.connect() as conn:
        row = conn.execute(
            select(runs.c.cost, runs.c.accepted_findings, projects.c.id.label("project_id"),
                   projects.c.name.label("project_name"), projects.c.github_repo)
            .join(projects, projects.c.id == runs.c.project_id).where(runs.c.id == run.id)
        ).one()
    if not row.github_repo:  # the API refuses to approve then; checked again here
        return _publish_failed(run.id, "no_github_repo", "This project has no GitHub repository")
    # NULL, unreadable or for another attempt means "not approved" (pr_description.PublishRun).
    try:
        approval = Approval.model_validate(row.accepted_findings)
    except ValidationError:
        approval = None
    if approval is None or approval.attempt != run.attempt_count or run.spec is None:
        return _publish_failed(run.id, "not_approved",
                               "The approval does not match the latest attempt; approve again")

    pr_run = PublishRun(id=str(run.id), prompt=run.prompt, spec=run.spec, approval=approval, cost=row.cost)
    folder = project_folder(row.project_name, row.project_id)
    files = {**_stored_files(engine, run),
             "README.md": render_readme(pr_run, folder=folder, project_name=row.project_name)}
    # Only fixed text, the slug ([a-z0-9-]) and the run id: no user text that
    # GitHub could turn into a mention or a link in a title or commit message.
    title = f"InfraPilot: {folder} (run {str(run.id)[:8]})"
    req = PublishRequest(
        repo=row.github_repo, branch=branch_name(str(run.id)), folder=folder, files=files,
        title=title, message=f"{title}\n\nGenerated by InfraPilot from run {run.id}.",
        body=build_pr_description(pr_run),
    )
    try:
        pr = ctx.publish(req)
    except PublishError as exc:
        log.warning("publish failed: %s", exc.cls, extra={"run_id": run.id, "status": S.PUBLISHING,
                                                          "error_class": exc.cls})
        return _publish_failed(run.id, exc.cls, exc.message)

    def write(c: Connection) -> None:
        _set_run(c, run.id, pr_url=pr.url, pr_number=pr.number, branch=pr.branch, error=None)
        c.execute(plain_insert(events).values(run_id=run.id, type="published", payload={
            "url": pr.url, "number": pr.number, "branch": pr.branch}))

    return Outcome(S.PUBLISHED, write)


Handler = Callable[[StepContext, Engine, RunView], Outcome]

HANDLERS: dict[RunStatus, Handler] = {
    S.PARSING: parsing,
    S.GENERATING: generating,
    S.VALIDATING: validating,
    S.REPAIRING: repairing,
    S.ESTIMATING: estimating,
    S.PUBLISHING: publishing,
}
