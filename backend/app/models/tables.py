"""The six tables of blueprint section 8.

Run status is a text column with a CHECK constraint built from RunStatus,
not a native Postgres enum: changing the status list is then a plain
drop-and-add of one constraint inside one transaction. The initial migration
freezes these lists; tests/unit/test_migration_statuses.py fails if they drift.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.runs.states import ACTIVE, RunStatus


def _sql_list(values: frozenset[RunStatus] | type[RunStatus]) -> str:
    # Sorted so the generated SQL is identical on every run.
    return ", ".join(f"'{v.value}'" for v in sorted(values))


STATUS_CHECK_SQL = f"status IN ({_sql_list(RunStatus)})"
ACTIVE_WHERE_SQL = f"status IN ({_sql_list(ACTIVE)})"


def _pk() -> Mapped[int]:
    return mapped_column(BigInteger, Identity(), primary_key=True)


def _created_at() -> Mapped[datetime]:
    return mapped_column(server_default=func.now())


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = _pk()
    name: Mapped[str] = mapped_column(Text)
    github_login: Mapped[str | None] = mapped_column(Text, unique=True)


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = _pk()
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(Text)
    github_repo: Mapped[str | None] = mapped_column(Text)  # "owner/name"
    created_at: Mapped[datetime] = _created_at()


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint(STATUS_CHECK_SQL, name="status"),
        # NULL keys never conflict, so submits without a key are not deduplicated.
        UniqueConstraint("project_id", "idempotency_key"),
        Index(
            "uq_runs_one_active_per_project",
            "project_id",
            unique=True,
            postgresql_where=text(ACTIVE_WHERE_SQL),
        ),
        Index("ix_runs_status_created_at", "status", "created_at"),
        Index("ix_runs_project_id_created_at", "project_id", text("created_at DESC")),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    parent_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))
    prompt: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=RunStatus.QUEUED.value)
    spec: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    explicit_paths: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    attempt_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    cost: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    cost_source: Mapped[str | None] = mapped_column(Text)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # Set at approval: {attempt, findings: [{check_id, resource, reason, ...}]} (app.runs.approval).
    accepted_findings: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    idempotency_key: Mapped[str | None] = mapped_column(Text)
    cancel_requested: Mapped[bool] = mapped_column(server_default=text("false"))
    locked_by: Mapped[str | None] = mapped_column(Text)
    heartbeat_at: Mapped[datetime | None]
    pr_url: Mapped[str | None] = mapped_column(Text)
    pr_number: Mapped[int | None] = mapped_column(Integer)
    branch: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class RunAttempt(Base):
    __tablename__ = "run_attempts"
    __table_args__ = (UniqueConstraint("run_id", "attempt_no"),)

    id: Mapped[int] = _pk()
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    attempt_no: Mapped[int] = mapped_column(Integer)
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB)
    spec_hash: Mapped[str] = mapped_column(Text)
    findings: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    patches: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    tool_results: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = _created_at()


class Artifact(Base):
    __tablename__ = "artifacts"
    # Unique rather than the blueprint's plain (run_id, attempt_no) index: it serves
    # the same lookups (leading columns) and lets a retried attempt upsert its files.
    __table_args__ = (UniqueConstraint("run_id", "attempt_no", "path"),)

    id: Mapped[int] = _pk()
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    attempt_no: Mapped[int] = mapped_column(Integer)
    path: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(Text)


class RunEvent(Base):
    __tablename__ = "run_events"
    __table_args__ = (Index("ix_run_events_run_id_id", "run_id", "id"),)

    id: Mapped[int] = _pk()  # also the SSE event id
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"))
    type: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = _created_at()
