"""Schema tests against the real PostgreSQL from docker compose (make db)."""
from __future__ import annotations

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.base import Base
from app.models.seed import seed_demo_user
from app.models.tables import Project, Run, RunAttempt, User
from app.runs.states import ACTIVE, RunStatus, assert_transition

pytestmark = pytest.mark.db

TABLES = {"users", "projects", "runs", "run_attempts", "artifacts", "run_events"}


def _project(session: Session, name: str = "p") -> Project:
    user = User(name="u")
    session.add(user)
    session.flush()
    project = Project(user_id=user.id, name=name)
    session.add(project)
    session.flush()
    return project


def _run(session: Session, project: Project, **kw) -> Run:
    run = Run(project_id=project.id, prompt="a bucket", **kw)
    session.add(run)
    session.flush()
    return run


def _insert_rejected(session: Session, row, constraint: str) -> None:
    """Insert must fail, and fail because of `constraint` (not an FK or NOT NULL)."""
    with pytest.raises(IntegrityError) as exc, session.begin_nested():
        session.add(row)
    assert exc.value.orig.diag.constraint_name == constraint


# --- migrations -----------------------------------------------------------

def test_upgrade_downgrade_upgrade(alembic_cfg: Config, engine: Engine):
    cfg = alembic_cfg

    command.downgrade(cfg, "base")
    assert TABLES.isdisjoint(inspect(engine).get_table_names())

    command.upgrade(cfg, "head")
    insp = inspect(engine)
    assert TABLES <= set(insp.get_table_names())
    run_indexes = {i["name"] for i in insp.get_indexes("runs")}
    assert {
        "uq_runs_one_active_per_project",
        "ix_runs_status_created_at",
        "ix_runs_project_id_created_at",
    } <= run_indexes
    assert "ix_run_events_run_id_id" in {i["name"] for i in insp.get_indexes("run_events")}

    assert "accepted_findings" in _run_columns(engine)  # 0002 ran
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0002"

    # The migration builds what the models describe (columns, types, keys, indexes).
    command.check(cfg)

    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    assert TABLES <= set(inspect(engine).get_table_names())


def _run_columns(engine: Engine) -> set[str]:
    return {c["name"] for c in inspect(engine).get_columns("runs")}


def test_0002_adds_and_removes_accepted_findings_cleanly(alembic_cfg: Config, engine: Engine):
    cfg = alembic_cfg
    assert "accepted_findings" in _run_columns(engine)
    with engine.begin() as conn:  # a run with acceptances, to see the downgrade keep the row
        uid = conn.execute(text("INSERT INTO users (name) VALUES ('u') RETURNING id")).scalar_one()
        pid = conn.execute(text("INSERT INTO projects (user_id, name) VALUES (:u, 'p') RETURNING id"),
                           {"u": uid}).scalar_one()
        conn.execute(text("INSERT INTO runs (project_id, prompt, status, accepted_findings) "
                          "VALUES (:p, 'keep me', 'READY', '{\"attempt\": 1, \"findings\": []}')"),
                     {"p": pid})
    try:
        command.downgrade(cfg, "0001")
        assert "accepted_findings" not in _run_columns(engine)
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT prompt FROM runs")) == "keep me"
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0001"
        command.upgrade(cfg, "head")
        assert "accepted_findings" in _run_columns(engine)
        with engine.connect() as conn:  # the value went with the column; the row stayed
            assert conn.execute(text("SELECT prompt, accepted_findings FROM runs")).one() == ("keep me", None)
        command.check(cfg)  # models and migrations agree again
    finally:
        command.upgrade(cfg, "head")
        with engine.begin() as conn:
            conn.execute(text("TRUNCATE users, projects, runs RESTART IDENTITY CASCADE"))


_DEFS = text("""
    SELECT c.relname || '.' || con.conname, pg_get_constraintdef(con.oid)
    FROM pg_constraint con JOIN pg_class c ON c.oid = con.conrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = :schema
    UNION ALL
    SELECT tablename || '.' || indexname, indexdef FROM pg_indexes WHERE schemaname = :schema
""")


def test_migration_matches_models_exactly(engine: Engine):
    """Names and definitions of every constraint and index, including CHECK text and
    partial-index predicates, which alembic's autogenerate comparison skips."""
    with engine.connect() as conn:
        trans = conn.begin()
        conn.execute(text("CREATE SCHEMA model_ref"))
        Base.metadata.create_all(conn.execution_options(schema_translate_map={None: "model_ref"}))
        from_migration = dict(conn.execute(_DEFS, {"schema": "public"}).all())
        from_models = {
            # Index defs always name the schema; FK targets only when off the search path.
            k: v.replace("REFERENCES model_ref.", "REFERENCES ").replace("ON model_ref.", "ON public.")
            for k, v in conn.execute(_DEFS, {"schema": "model_ref"}).all()
        }
        trans.rollback()
    from_migration.pop("alembic_version.alembic_version_pkc")
    assert from_migration == from_models


def test_partial_index_predicate_is_the_active_set(engine: Engine):
    with engine.connect() as conn:
        indexdef = conn.scalar(
            text("SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_runs_one_active_per_project'")
        )
    for status in RunStatus:
        assert (f"'{status.value}'" in indexdef) == (status in ACTIVE), status


# --- one active run per project -------------------------------------------

def test_second_active_run_in_same_project_is_rejected(session: Session):
    project = _project(session)
    first = _run(session, project)
    assert first.status == RunStatus.QUEUED  # server default

    _insert_rejected(
        session, Run(project_id=project.id, prompt="again"), "uq_runs_one_active_per_project"
    )


def test_new_run_allowed_after_first_reaches_terminal_status(session: Session):
    project = _project(session)
    first = _run(session, project)

    assert_transition(RunStatus(first.status), RunStatus.CANCELED)
    first.status = RunStatus.CANCELED
    session.flush()

    second = _run(session, project)
    assert second.status == RunStatus.QUEUED


def test_active_runs_in_different_projects_are_allowed(session: Session):
    _run(session, _project(session, "a"))
    _run(session, _project(session, "b"))


# --- idempotency key ------------------------------------------------------

def test_duplicate_idempotency_key_in_same_project_is_rejected(session: Session):
    project = _project(session)
    first = _run(session, project, idempotency_key="k1")
    # End the first run so the active-run index cannot be what rejects the duplicate.
    first.status = RunStatus.CANCELED
    session.flush()

    _insert_rejected(
        session,
        Run(project_id=project.id, prompt="dup", idempotency_key="k1"),
        "uq_runs_project_id_idempotency_key",
    )


def test_same_idempotency_key_in_other_project_is_allowed(session: Session):
    _run(session, _project(session, "a"), idempotency_key="k1")
    _run(session, _project(session, "b"), idempotency_key="k1")


# --- attempts -------------------------------------------------------------

def test_duplicate_attempt_number_is_rejected(session: Session):
    run = _run(session, _project(session))
    session.add(RunAttempt(run_id=run.id, attempt_no=1, spec={}, spec_hash="h"))
    session.flush()

    _insert_rejected(
        session,
        RunAttempt(run_id=run.id, attempt_no=1, spec={}, spec_hash="h"),
        "uq_run_attempts_run_id_attempt_no",
    )
    session.add(RunAttempt(run_id=run.id, attempt_no=2, spec={}, spec_hash="h"))
    session.flush()


# --- status constraint ----------------------------------------------------

def test_unknown_status_is_rejected(session: Session):
    project = _project(session)
    _insert_rejected(
        session, Run(project_id=project.id, prompt="x", status="BOGUS"), "ck_runs_status"
    )


def test_every_known_status_is_accepted(session: Session):
    for status in RunStatus:
        # A fresh project each time, so the active-run index never interferes.
        _run(session, _project(session, status.value), status=status)


# --- seed -----------------------------------------------------------------

def test_seed_is_idempotent(session: Session):
    first = seed_demo_user(session)
    second = seed_demo_user(session)
    assert first.id == second.id
    assert session.scalar(text("SELECT count(*) FROM users WHERE name = 'Demo user'")) == 1
