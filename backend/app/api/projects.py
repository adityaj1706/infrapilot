"""Projects: create, list with each project's latest run, and delete."""
from __future__ import annotations

from fastapi import APIRouter, Response, status
from sqlalchemy import delete, insert, select
from sqlalchemy.dialects.postgresql import distinct_on

from app.api.deps import EngineDep, UserIdDep, projects, runs
from app.api.errors import ApiError, not_found
from app.api.schemas import ProjectCreate, ProjectOut, ProjectWithLastRun, RunSummary
from app.runs.states import ACTIVE, RunStatus

router = APIRouter(tags=["projects"])


@router.post("/projects", status_code=status.HTTP_201_CREATED, response_model=ProjectOut)
def create_project(body: ProjectCreate, engine: EngineDep, user_id: UserIdDep) -> ProjectOut:
    with engine.begin() as conn:
        row = conn.execute(
            insert(projects)
            .values(user_id=user_id, name=body.name, github_repo=body.github_repo)
            .returning(projects.c.id, projects.c.name, projects.c.github_repo, projects.c.created_at)
        ).one()
    return ProjectOut(**row._mapping)


@router.get("/projects", response_model=list[ProjectWithLastRun])
def list_projects(engine: EngineDep, user_id: UserIdDep) -> list[ProjectWithLastRun]:
    # Newest run per project in one query (served by ix_runs_project_id_created_at).
    last = (
        select(runs.c.project_id, runs.c.id, runs.c.status, runs.c.created_at)
        .ext(distinct_on(runs.c.project_id))
        .order_by(runs.c.project_id, runs.c.created_at.desc(), runs.c.id)
        .subquery()
    )
    with engine.connect() as conn:
        rows = conn.execute(
            select(projects.c.id, projects.c.name, projects.c.github_repo, projects.c.created_at,
                   last.c.id.label("run_id"), last.c.status, last.c.created_at.label("run_created_at"))
            .outerjoin(last, last.c.project_id == projects.c.id)
            .where(projects.c.user_id == user_id)
            .order_by(projects.c.created_at.desc(), projects.c.id.desc())
        ).all()
    return [
        ProjectWithLastRun(
            id=r.id, name=r.name, github_repo=r.github_repo, created_at=r.created_at,
            last_run=None if r.run_id is None
            else RunSummary(id=r.run_id, status=r.status, created_at=r.run_created_at),
        )
        for r in rows
    ]


@router.delete("/projects/{project_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
def delete_project(project_id: int, engine: EngineDep, user_id: UserIdDep) -> Response:
    """Delete a project with all its runs, unless one of them is active (409 project_busy).

    One transaction, locks in a fixed order:
    1. The project row, FOR UPDATE. A concurrent submit's insert takes FOR KEY SHARE on
       this row (its foreign key check), which conflicts: if the insert came first we
       wait for it and step 2 sees its run; if we came first, the insert waits, then
       fails its foreign key check once we commit (submit answers 404).
    2. Every run of the project, FOR UPDATE, so an approve cannot move a READY run to
       PUBLISHING (active) between our check and the delete.
    Runs, attempts, artifacts and events go with the project through ON DELETE CASCADE.
    Pull requests already opened on GitHub are not touched.
    """
    with engine.begin() as conn:
        found = conn.scalar(select(projects.c.id).where(
            projects.c.id == project_id, projects.c.user_id == user_id).with_for_update())
        if found is None:
            raise not_found("project")
        rows = conn.execute(select(runs.c.id, runs.c.status).where(runs.c.project_id == project_id)
                            .order_by(runs.c.created_at, runs.c.id).with_for_update()).all()
        active = [str(r.id) for r in rows if RunStatus(r.status) in ACTIVE]
        if active:  # raising inside begin() rolls back: nothing is deleted
            raise ApiError(409, "project_busy", "this project has runs still working; wait for them to "
                           "finish or cancel them, then delete again", active_run_ids=active)
        conn.execute(delete(projects).where(projects.c.id == project_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
