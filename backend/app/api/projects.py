"""Projects: create, and list with each project's latest run."""
from __future__ import annotations

from fastapi import APIRouter, status
from sqlalchemy import insert, select
from sqlalchemy.dialects.postgresql import distinct_on

from app.api.deps import EngineDep, UserIdDep, projects, runs
from app.api.schemas import ProjectCreate, ProjectOut, ProjectWithLastRun, RunSummary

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
