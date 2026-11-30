"""Request and response bodies. Routes return these, never ORM rows."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_PROMPT_CHARS = 4000


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- errors ----------------------------------------------------------------


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorBody(BaseModel):
    error: ErrorDetail


# --- projects --------------------------------------------------------------


class ProjectCreate(_Body):
    name: str = Field(min_length=1, max_length=100)
    github_repo: str | None = Field(
        default=None, max_length=200, pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"
    )

    @field_validator("name")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be blank")
        return v


class RunSummary(BaseModel):
    id: uuid.UUID
    status: str
    created_at: datetime


class ProjectOut(BaseModel):
    id: int
    name: str
    github_repo: str | None
    created_at: datetime


class ProjectWithLastRun(ProjectOut):
    last_run: RunSummary | None


# --- runs ------------------------------------------------------------------


class RunCreate(_Body):
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS)

    @field_validator("prompt")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be blank")
        return v


class RunAccepted(BaseModel):
    run_id: uuid.UUID
    status: str


class AttemptSummary(BaseModel):
    attempt_no: int
    spec_hash: str
    findings_count: int
    duration_ms: int | None
    created_at: datetime


class RunOut(BaseModel):
    id: uuid.UUID
    project_id: int
    status: str
    prompt: str
    spec: dict[str, Any] | None
    explicit_paths: list[str]
    attempt_count: int
    attempts: list[AttemptSummary]
    cost: dict[str, Any] | None
    cost_source: str | None
    error: dict[str, Any] | None
    cancel_requested: bool
    pr: None = None  # filled by the publishing task
    created_at: datetime
    updated_at: datetime


class FileOut(BaseModel):
    path: str
    content: str
    sha256: str


class RunFiles(BaseModel):
    attempt: int | None  # null when the run has produced no files yet
    files: list[FileOut]


class CancelResult(BaseModel):
    status: str
    cancel_requested: bool
