"""Developer helper: queue one run for the demo user's project.

    python -m app.runs.enqueue --prompt "a private bucket for assets"

Creates the demo user and the "demo" project if they do not exist. The
worker's PARSING step sends the prompt to the configured LLM (LLM_PROVIDER).
A one-off developer command: two copies
racing each other to create the project is not handled.
"""
from __future__ import annotations

import argparse
import sys
import uuid

from sqlalchemy import Connection, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.seed import seed_demo_user
from app.models.tables import Project, Run, RunEvent
from app.runs.states import RunStatus
from app.spec.secrets import find_secret, secret_message

DEMO_PROJECT_NAME = "demo"
ONE_ACTIVE_INDEX = "uq_runs_one_active_per_project"


def insert_created_event(conn: Connection | Session, run_id: uuid.UUID) -> None:
    """The run's first event. Call it in the transaction that inserts the run,
    so a run never exists without it and every event stream starts at QUEUED."""
    conn.execute(insert(RunEvent.__table__).values(
        run_id=run_id, type="created", payload={"status": RunStatus.QUEUED.value}))


def enqueue(session: Session, prompt: str) -> Run:
    user = seed_demo_user(session)
    project = session.scalar(
        select(Project).where(Project.user_id == user.id, Project.name == DEMO_PROJECT_NAME)
    )
    if project is None:
        project = Project(user_id=user.id, name=DEMO_PROJECT_NAME)
        session.add(project)
        session.flush()
    run = Run(project_id=project.id, prompt=prompt)
    session.add(run)
    session.flush()
    insert_created_event(session, run.id)
    return run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.runs.enqueue", description=__doc__.split("\n")[0])
    parser.add_argument("--prompt", required=True, help="the request text")
    args = parser.parse_args(argv)
    if not args.prompt.strip():
        parser.error("--prompt must not be empty")
    if (kind := find_secret(args.prompt)) is not None:
        print(f"error: {secret_message(kind)}", file=sys.stderr)
        return 2

    from app.core.db import make_engine

    engine = make_engine()
    try:
        with Session(engine) as session, session.begin():
            run = enqueue(session, args.prompt)
            run_id = run.id
    except IntegrityError as exc:
        if getattr(exc.orig, "diag", None) and exc.orig.diag.constraint_name == ONE_ACTIVE_INDEX:
            print("error: the demo project already has an active run; wait for it to finish",
                  file=sys.stderr)
            return 1
        raise
    finally:
        engine.dispose()
    print(f"queued run {run_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
