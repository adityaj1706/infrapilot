"""Runs: submit, read status, files and findings, cancel, approve, pull request.

Concurrency rests on database constraints, never on check-then-insert:
`uq_runs_one_active_per_project` allows one active run per project, and
`uq_runs_project_id_idempotency_key` makes a repeated submit find the first
run. A losing concurrent insert waits on the unique index until the winner
commits, then fails, and we read the winner's row.
"""
from __future__ import annotations

import logging
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Header, Query, status
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import Connection, Engine, exists, func, insert, select, update
from sqlalchemy.exc import IntegrityError

from app.api.deps import (
    EngineDep,
    UserIdDep,
    assert_run_visible,
    owned_project,
    owned_run_query,
    projects,
    runs,
)
from app.api.errors import ApiError, not_found
from app.api.schemas import (
    ApproveRequest,
    ApproveResult,
    AttemptSummary,
    CancelResult,
    Cost,
    FileOut,
    PullRequestOut,
    RunAccepted,
    RunCreate,
    RunFiles,
    RunFindings,
    RunOut,
)
from app.findings.models import Finding
from app.findings.report import (
    AttemptRecord,
    applied_patches,
    fixed_by_repair,
    no_longer_reported,
    scan_completed,
)
from app.models.tables import Artifact, RunAttempt, RunEvent
from app.runs.approval import Acceptance, Approval, check_approval, describe
from app.runs.enqueue import ONE_ACTIVE_INDEX, insert_created_event
from app.runs.states import ACTIVE, TERMINAL, RunStatus, assert_transition
from app.spec.secrets import find_secret, secret_message

S = RunStatus
attempts, artifacts, events = RunAttempt.__table__, Artifact.__table__, RunEvent.__table__

IDEMPOTENCY_INDEX = "uq_runs_project_id_idempotency_key"
# Foreign keys a submit can violate when a delete wins the race (app.api.projects).
PROJECT_FK = "fk_runs_project_id_projects"
PARENT_FK = "fk_runs_parent_run_id_runs"
# Retries when the conflicting active run finishes before we can name it.
SUBMIT_TRIES = 3

router = APIRouter(tags=["runs"])
log = logging.getLogger(__name__)

IdempotencyKey = Annotated[
    str | None, Header(alias="Idempotency-Key", min_length=1, max_length=255)
]


# --- submit ---------------------------------------------------------------


def _insert_run(engine: Engine, project_id: int, prompt: str, key: str | None,
                parent: uuid.UUID | None) -> RunAccepted:
    with engine.begin() as conn:
        row = conn.execute(
            insert(runs).values(project_id=project_id, prompt=prompt, idempotency_key=key,
                                parent_run_id=parent)
            .returning(runs.c.id, runs.c.status)
        ).one()
        insert_created_event(conn, row.id)
    return RunAccepted(run_id=row.id, status=row.status)


def _explain_conflict(conn: Connection, project_id: int, prompt: str, key: str | None,
                      parent: uuid.UUID | None, constraint: str | None) -> RunAccepted | None:
    """After a violation of one of the two run indexes: the replayed run, an ApiError,
    or None to retry."""
    # The key is checked first: a retried submit usually hits BOTH constraints,
    # because the run it created is still active.
    if key is not None:
        existing = conn.execute(
            select(runs.c.id, runs.c.status, runs.c.prompt, runs.c.parent_run_id)
            .where(runs.c.project_id == project_id, runs.c.idempotency_key == key)
        ).first()
        if existing is not None:
            if existing.prompt != prompt or existing.parent_run_id != parent:
                raise ApiError(409, "idempotency_key_reused",
                               "this Idempotency-Key was already used with a different request",
                               run_id=str(existing.id))
            return RunAccepted(run_id=existing.id, status=existing.status)
    if constraint == ONE_ACTIVE_INDEX:
        active_id = conn.scalar(
            select(runs.c.id).where(runs.c.project_id == project_id,
                                    runs.c.status.in_([s.value for s in ACTIVE]))
        )
        if active_id is not None:
            raise ApiError(409, "run_active", "this project already has an active run",
                           active_run_id=str(active_id))
        return None  # it finished meanwhile: try again
    return None  # the keyed run was deleted meanwhile: try again


@router.post("/projects/{project_id}/runs", status_code=status.HTTP_202_ACCEPTED,
             response_model=RunAccepted)
def submit_run(project_id: int, body: RunCreate, engine: EngineDep, user_id: UserIdDep,
               idempotency_key: IdempotencyKey = None) -> RunAccepted:
    parent = body.parent_run_id
    with engine.connect() as conn:
        owned_project(conn, project_id, user_id)
        # Same project (so the same owner). One answer for "missing", "another user's" and
        # "another project's", so the response never tells them apart.
        if parent is not None and conn.scalar(select(runs.c.id).where(
                runs.c.id == parent, runs.c.project_id == project_id)) is None:
            raise ApiError(422, "invalid_parent_run", "parent_run_id is not a run of this project")
    # Before the run is stored: the prompt is later sent to an external LLM.
    if (kind := find_secret(body.prompt)) is not None:
        raise ApiError(422, "possible_secret", secret_message(kind), kind=kind)
    for _ in range(SUBMIT_TRIES):
        try:
            return _insert_run(engine, project_id, body.prompt, idempotency_key, parent)
        except IntegrityError as exc:
            constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            if constraint in (PROJECT_FK, PARENT_FK):
                # A delete committed between the check above and the insert; the insert
                # rolled back, so nothing is left behind. Report what is gone.
                with engine.connect() as conn:
                    owned_project(conn, project_id, user_id)  # 404 if the project went
                raise ApiError(422, "invalid_parent_run", "parent_run_id is not a run of this project") \
                    from None
            if constraint not in (ONE_ACTIVE_INDEX, IDEMPOTENCY_INDEX):
                raise  # not a conflict we can explain: a generic 500, logged in full
        with engine.connect() as conn:
            result = _explain_conflict(conn, project_id, body.prompt, idempotency_key, parent,
                                       constraint)
        if result is not None:
            return result
    raise ApiError(503, "busy", "the project's runs changed repeatedly; try again")


# --- read -----------------------------------------------------------------


def _records(conn: Connection, run_id: uuid.UUID, upto: int | None = None) -> list[AttemptRecord]:
    query = select(attempts.c.attempt_no, attempts.c.spec, attempts.c.findings, attempts.c.patches,
                   attempts.c.tool_results).where(attempts.c.run_id == run_id)
    if upto is not None:
        query = query.where(attempts.c.attempt_no <= upto)
    return [
        AttemptRecord(attempt_no=r.attempt_no, spec=r.spec,
                      findings=[Finding.model_validate(f) for f in r.findings],
                      patches=r.patches, validated=scan_completed(r.tool_results))
        for r in conn.execute(query.order_by(attempts.c.attempt_no))
    ]


_cost_adapter: TypeAdapter[Cost] = TypeAdapter(Cost)


def _stored_cost(run_id: uuid.UUID, raw: dict[str, Any] | None) -> Cost | None:
    # The worker writes cost with the same models. An unreadable value (hand-edited
    # row, older shape) shows as "no cost" instead of breaking the whole run page.
    if raw is None:
        return None
    try:
        return _cost_adapter.validate_python(raw)
    except ValidationError:
        log.warning("stored cost unreadable", extra={"run_id": run_id})
        return None


def _pr(r: Any) -> PullRequestOut | None:
    if r.pr_url is None or r.pr_number is None or r.branch is None:
        return None
    return PullRequestOut(url=r.pr_url, number=r.pr_number, branch=r.branch)


def _stored_approval(run_id: uuid.UUID, raw: dict[str, Any] | None) -> Approval | None:
    if raw is None:
        return None
    try:
        return Approval.model_validate(raw)
    except ValidationError:
        log.warning("stored acceptances unreadable", extra={"run_id": run_id})
        return None


@router.get("/runs/{run_id}", response_model=RunOut)
def get_run(run_id: uuid.UUID, engine: EngineDep, user_id: UserIdDep) -> RunOut:
    with engine.connect() as conn:
        r = conn.execute(owned_run_query(run_id, user_id)).first()
        if r is None:
            raise not_found("run")
        rows = conn.execute(
            select(attempts.c.attempt_no, attempts.c.spec_hash, attempts.c.duration_ms,
                   attempts.c.created_at,
                   func.jsonb_array_length(attempts.c.findings).label("findings_count"))
            .where(attempts.c.run_id == run_id).order_by(attempts.c.attempt_no)
        ).all()
        repairs = applied_patches(_records(conn, run_id))
        replay = conn.scalar(select(exists().where(events.c.run_id == run_id, events.c.type == "replay")))
    return RunOut(
        parent_run_id=r.parent_run_id, replay=bool(replay),
        accepted_findings=_stored_approval(r.id, r.accepted_findings),
        id=r.id, project_id=r.project_id, status=r.status, prompt=r.prompt, spec=r.spec,
        explicit_paths=r.explicit_paths, attempt_count=r.attempt_count,
        attempts=[AttemptSummary(**a._mapping) for a in rows], repairs=repairs,
        cost=_stored_cost(r.id, r.cost), cost_source=r.cost_source, error=r.error,
        cancel_requested=r.cancel_requested, pr=_pr(r), created_at=r.created_at, updated_at=r.updated_at,
    )


@router.get("/runs/{run_id}/pr", response_model=PullRequestOut)
def get_pr(run_id: uuid.UUID, engine: EngineDep, user_id: UserIdDep) -> PullRequestOut:
    """The run's pull request; 404 until it is published."""
    with engine.connect() as conn:
        r = conn.execute(owned_run_query(run_id, user_id, runs.c.pr_url, runs.c.pr_number,
                                         runs.c.branch)).first()
    if r is None:
        raise not_found("run")
    if (pr := _pr(r)) is None:
        raise not_found("pull request")
    return pr


@router.get("/runs/{run_id}/files", response_model=RunFiles)
def get_files(run_id: uuid.UUID, engine: EngineDep, user_id: UserIdDep,
              attempt: Annotated[int | None, Query(ge=1)] = None) -> RunFiles:
    with engine.connect() as conn:
        assert_run_visible(conn, run_id, user_id)
        if attempt is None:
            attempt = conn.scalar(select(func.max(artifacts.c.attempt_no))
                                  .where(artifacts.c.run_id == run_id))
            if attempt is None:
                return RunFiles(attempt=None, files=[])
        rows = conn.execute(
            select(artifacts.c.path, artifacts.c.content, artifacts.c.sha256)
            .where(artifacts.c.run_id == run_id, artifacts.c.attempt_no == attempt)
            .order_by(artifacts.c.path)
        ).all()
    if not rows:
        raise ApiError(404, "not_found", f"attempt {attempt} has no files")
    return RunFiles(attempt=attempt, files=[FileOut(**f._mapping) for f in rows])


@router.get("/runs/{run_id}/findings", response_model=RunFindings)
def get_findings(run_id: uuid.UUID, engine: EngineDep, user_id: UserIdDep,
                 attempt: Annotated[int | None, Query(ge=1)] = None) -> RunFindings:
    """The attempt's classified findings (newest attempt by default), and the
    findings earlier attempts had that repair fixed by this one."""
    with engine.connect() as conn:
        assert_run_visible(conn, run_id, user_id)
        if attempt is None:
            attempt = conn.scalar(select(func.max(attempts.c.attempt_no)).where(attempts.c.run_id == run_id))
            if attempt is None:
                return RunFindings(attempt=None, validated=False, findings=[], fixed=[],
                                   no_longer_reported=[])
        records = _records(conn, run_id, upto=attempt)
    target = next((r for r in records if r.attempt_no == attempt), None)
    if target is None:
        raise ApiError(404, "not_found", f"attempt {attempt} does not exist")
    return RunFindings(attempt=attempt, validated=target.validated, findings=target.findings,
                       fixed=fixed_by_repair(records, attempt),
                       no_longer_reported=no_longer_reported(records, attempt))


# --- cancel ---------------------------------------------------------------


def _event(conn: Connection, run_id: uuid.UUID, type_: str, payload: dict[str, Any]) -> None:
    conn.execute(insert(events).values(run_id=run_id, type=type_, payload=payload))


@router.post("/runs/{run_id}/cancel", status_code=status.HTTP_202_ACCEPTED,
             response_model=CancelResult)
def cancel_run(run_id: uuid.UUID, engine: EngineDep, user_id: UserIdDep) -> CancelResult:
    with engine.begin() as conn:
        # FOR UPDATE: a worker's claim (FOR UPDATE SKIP LOCKED) skips this row
        # until we commit, and we wait for a claim already in progress.
        row = conn.execute(
            owned_run_query(run_id, user_id, runs.c.status, runs.c.locked_by, runs.c.cancel_requested)
            .with_for_update(of=runs)
        ).first()
        if row is None:
            raise not_found("run")
        current = S(row.status)

        if current == S.READY or (current == S.QUEUED and row.locked_by is None):
            assert_transition(current, S.CANCELED)
            conn.execute(update(runs).where(runs.c.id == run_id).values(
                status=S.CANCELED.value, locked_by=None, heartbeat_at=None, updated_at=func.now()))
            _event(conn, run_id, "status", {"from": current.value, "to": S.CANCELED.value})
            return CancelResult(status=S.CANCELED.value, cancel_requested=row.cancel_requested)

        if current == S.PUBLISHING or current in TERMINAL:
            reason = ("its pull request is being created" if current == S.PUBLISHING
                      else "it has already finished")
            raise ApiError(409, "not_cancelable", f"run is {current.value}; cannot cancel: {reason}",
                           status=current.value)

        # A worker holds the run: ask it to stop; it moves the run to CANCELED.
        assert_transition(current, S.CANCELED)  # the move the worker will make
        if not row.cancel_requested:
            conn.execute(update(runs).where(runs.c.id == run_id)
                         .values(cancel_requested=True, updated_at=func.now()))
            _event(conn, run_id, "cancel_requested", {"status": current.value})
        return CancelResult(status=current.value, cancel_requested=True)


# --- approve --------------------------------------------------------------


def _approve(engine: Engine, run_id: uuid.UUID, user_id: int, body: ApproveRequest) -> None:
    """Check the gate and move READY -> PUBLISHING, all in one transaction.
    Raises ApiError, or IntegrityError from the active-run index."""
    with engine.begin() as conn:
        # FOR UPDATE: a second approve waits here, then sees PUBLISHING and gets 409.
        row = conn.execute(
            owned_run_query(run_id, user_id, runs.c.status, runs.c.attempt_count, projects.c.github_repo)
            .with_for_update(of=runs)
        ).first()
        if row is None:
            raise not_found("run")
        current = S(row.status)
        if current != S.READY:
            raise ApiError(409, "not_ready", f"run is {current.value}; only a READY run can be approved",
                           status=current.value)
        if not row.github_repo:  # never send a run to PUBLISHING just to bounce back
            raise ApiError(409, "no_github_repo", "this project has no GitHub repository to open the pull "
                           "request in; create a project with a repository (owner/name)")
        stored = conn.scalar(select(attempts.c.findings).where(
            attempts.c.run_id == run_id, attempts.c.attempt_no == row.attempt_count))
        findings = [Finding.model_validate(f) for f in stored or []]
        gate = check_approval(findings, [Acceptance(a.check_id, a.resource, a.reason)
                                         for a in body.accepted_findings])
        if not gate.ok:
            raise ApiError(409, "approval_incomplete", describe(gate),
                           missing=gate.missing, blank=gate.blank, duplicate=gate.duplicate,
                           unmatched=gate.unmatched)

        assert_transition(current, S.PUBLISHING)
        approval = Approval(attempt=row.attempt_count, findings=gate.accepted)
        # PUBLISHING is active: if another run in the project is active, this UPDATE
        # violates uq_runs_one_active_per_project and the whole transaction rolls back.
        conn.execute(update(runs).where(runs.c.id == run_id).values(
            status=S.PUBLISHING.value, accepted_findings=approval.model_dump(mode="json"),
            error=None, updated_at=func.now()))
        _event(conn, run_id, "status", {"from": current.value, "to": S.PUBLISHING.value})
        _event(conn, run_id, "approved", {"attempt": row.attempt_count, "accepted": len(gate.accepted)})


@router.post("/runs/{run_id}/approve", status_code=status.HTTP_202_ACCEPTED,
             response_model=ApproveResult)
def approve_run(run_id: uuid.UUID, body: ApproveRequest, engine: EngineDep,
                user_id: UserIdDep) -> ApproveResult:
    """Accept every open finding with a reason and start publishing."""
    try:
        _approve(engine, run_id, user_id, body)
    except IntegrityError as exc:
        if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) != ONE_ACTIVE_INDEX:
            raise
        # Rolled back: nothing was written. Name the run that holds the slot.
        with engine.connect() as conn:
            project_id = conn.scalar(select(runs.c.project_id).where(runs.c.id == run_id))
            active_id = conn.scalar(select(runs.c.id).where(
                runs.c.project_id == project_id, runs.c.status.in_([s.value for s in ACTIVE])))
        details = {"active_run_id": str(active_id)} if active_id is not None else {}
        raise ApiError(409, "run_active", "another run in this project is still working; approve again "
                       "when it has finished", **details) from None
    return ApproveResult(status=S.PUBLISHING)
