"""Initial schema: users, projects, runs, run_attempts, artifacts, run_events.

Revision ID: 0001
Revises:
Create Date: 2026-11-28

The status lists below are frozen copies of app.runs.states, not imports:
re-running an old migration must build the schema it built when written.
tests/unit/test_migration_statuses.py fails if they drift from states.py;
the fix is a new migration that replaces the CHECK and the partial index.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RUN_STATUSES = (
    "CANCELED", "ESTIMATING", "FAILED", "GENERATING", "PARSING", "PUBLISHED",
    "PUBLISHING", "QUEUED", "READY", "REJECTED", "REPAIRING", "VALIDATING",
)
ACTIVE_STATUSES = (
    "ESTIMATING", "GENERATING", "PARSING", "PUBLISHING", "QUEUED", "REPAIRING", "VALIDATING",
)


def _in_list(values: Sequence[str]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _pk() -> sa.Column:
    return sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False)


def _ts(name: str, nullable: bool = False) -> sa.Column:
    default = None if nullable else sa.func.now()
    return sa.Column(name, sa.DateTime(timezone=True), server_default=default, nullable=nullable)


def _jsonb(name: str, default: str | None = None) -> sa.Column:
    server_default = sa.text(f"'{default}'::jsonb") if default is not None else None
    return sa.Column(name, postgresql.JSONB(), server_default=server_default, nullable=default is None)


def _run_fk(table: str) -> tuple[sa.Column, sa.ForeignKeyConstraint]:
    return sa.Column("run_id", sa.Uuid(), nullable=False), sa.ForeignKeyConstraint(
        ["run_id"], ["runs.id"], name=f"fk_{table}_run_id_runs", ondelete="CASCADE"
    )


def upgrade() -> None:
    op.create_table(
        "users",
        _pk(),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("github_login", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_users"),
        sa.UniqueConstraint("github_login", name="uq_users_github_login"),
    )
    op.create_table(
        "projects",
        _pk(),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("github_repo", sa.Text(), nullable=True),
        _ts("created_at"),
        sa.PrimaryKeyConstraint("id", name="pk_projects"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_projects_user_id_users", ondelete="CASCADE"
        ),
    )
    op.create_table(
        "runs",
        sa.Column("id", sa.Uuid(), server_default=sa.func.gen_random_uuid(), nullable=False),
        sa.Column("project_id", sa.BigInteger(), nullable=False),
        sa.Column("parent_run_id", sa.Uuid(), nullable=True),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="QUEUED", nullable=False),
        _jsonb("spec"),
        _jsonb("explicit_paths", "[]"),
        sa.Column("attempt_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        _jsonb("cost"),
        sa.Column("cost_source", sa.Text(), nullable=True),
        _jsonb("error"),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column("cancel_requested", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("locked_by", sa.Text(), nullable=True),
        _ts("heartbeat_at", nullable=True),
        sa.Column("pr_url", sa.Text(), nullable=True),
        sa.Column("pr_number", sa.Integer(), nullable=True),
        sa.Column("branch", sa.Text(), nullable=True),
        _ts("created_at"),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("id", name="pk_runs"),
        sa.ForeignKeyConstraint(
            ["project_id"], ["projects.id"], name="fk_runs_project_id_projects", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["parent_run_id"], ["runs.id"], name="fk_runs_parent_run_id_runs", ondelete="SET NULL"
        ),
        sa.CheckConstraint(f"status IN ({_in_list(RUN_STATUSES)})", name=op.f("ck_runs_status")),
        sa.UniqueConstraint("project_id", "idempotency_key", name="uq_runs_project_id_idempotency_key"),
    )
    op.create_index(
        "uq_runs_one_active_per_project",
        "runs",
        ["project_id"],
        unique=True,
        postgresql_where=sa.text(f"status IN ({_in_list(ACTIVE_STATUSES)})"),
    )
    op.create_index("ix_runs_status_created_at", "runs", ["status", "created_at"])
    op.create_index("ix_runs_project_id_created_at", "runs", ["project_id", sa.text("created_at DESC")])

    col, fk = _run_fk("run_attempts")
    op.create_table(
        "run_attempts",
        _pk(),
        col,
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("spec", postgresql.JSONB(), nullable=False),
        sa.Column("spec_hash", sa.Text(), nullable=False),
        _jsonb("findings", "[]"),
        _jsonb("patches", "[]"),
        _jsonb("tool_results"),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        _ts("created_at"),
        sa.PrimaryKeyConstraint("id", name="pk_run_attempts"),
        fk,
        sa.UniqueConstraint("run_id", "attempt_no", name="uq_run_attempts_run_id_attempt_no"),
    )

    col, fk = _run_fk("artifacts")
    op.create_table(
        "artifacts",
        _pk(),
        col,
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_artifacts"),
        fk,
        sa.UniqueConstraint("run_id", "attempt_no", "path", name="uq_artifacts_run_id_attempt_no_path"),
    )

    col, fk = _run_fk("run_events")
    op.create_table(
        "run_events",
        _pk(),
        col,
        sa.Column("type", sa.Text(), nullable=False),
        _jsonb("payload", "{}"),
        _ts("created_at"),
        sa.PrimaryKeyConstraint("id", name="pk_run_events"),
        fk,
    )
    op.create_index("ix_run_events_run_id_id", "run_events", ["run_id", "id"])


def downgrade() -> None:
    # Children first; dropping a table drops its indexes and constraints.
    for table in ("run_events", "artifacts", "run_attempts", "runs", "projects", "users"):
        op.drop_table(table)
