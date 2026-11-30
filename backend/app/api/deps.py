"""Request dependencies: the engine, and the demo user every P0 request acts as."""
from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import Depends, Request
from sqlalchemy import Connection, Engine, Select, select

from app.api.errors import ApiError, not_found
from app.models.seed import DEMO_USER_NAME
from app.models.tables import Project, Run, User

users, projects, runs = User.__table__, Project.__table__, Run.__table__


def get_engine(request: Request) -> Engine:
    return request.app.state.engine


EngineDep = Annotated[Engine, Depends(get_engine)]


def get_user_id(engine: EngineDep) -> int:
    with engine.connect() as conn:
        user_id = conn.scalar(
            select(users.c.id)
            .where(users.c.name == DEMO_USER_NAME, users.c.github_login.is_(None))
            .order_by(users.c.id).limit(1)
        )
    if user_id is None:
        # Not created here: seed_demo_user is not safe against concurrent requests.
        raise ApiError(503, "demo_user_missing", "the demo user does not exist; run `make seed`")
    return user_id


UserIdDep = Annotated[int, Depends(get_user_id)]


def owned_project(conn: Connection, project_id: int, user_id: int) -> Any:
    row = conn.execute(
        select(projects).where(projects.c.id == project_id, projects.c.user_id == user_id)
    ).first()
    if row is None:
        raise not_found("project")
    return row


def owned_run_query(run_id: uuid.UUID, user_id: int, *cols: Any) -> Select[Any]:
    """SELECT on runs joined to its project; rows of other users' runs are never returned."""
    return (
        select(*(cols or (runs,)))
        .join(projects, projects.c.id == runs.c.project_id)
        .where(runs.c.id == run_id, projects.c.user_id == user_id)
    )


def assert_run_visible(conn: Connection, run_id: uuid.UUID, user_id: int) -> None:
    if conn.execute(owned_run_query(run_id, user_id, runs.c.id)).first() is None:
        raise not_found("run")
