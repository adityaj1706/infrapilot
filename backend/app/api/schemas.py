"""Request and response bodies. Routes return these, never ORM rows."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.findings.models import Finding
from app.findings.report import AppliedPatch, FixedFinding, GoneFinding
from app.integrations.infracost import CostEstimate, CostUnavailable
from app.runs.approval import MAX_ACCEPTANCES, MAX_REASON_CHARS, Approval
from app.runs.states import RunStatus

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
    status: RunStatus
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
    # Retry: the run this one repeats. Must be a run of the same project (422 otherwise).
    parent_run_id: uuid.UUID | None = None

    @field_validator("prompt")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be blank")
        return v


class RunAccepted(BaseModel):
    run_id: uuid.UUID
    status: RunStatus


class AttemptSummary(BaseModel):
    attempt_no: int
    spec_hash: str
    findings_count: int
    duration_ms: int | None
    created_at: datetime


# "infracost": an estimate; "unavailable": why there is none. Null before ESTIMATING
# (and for runs estimated before Task 15, whose cost_source is "unavailable").
Cost = Annotated[CostEstimate | CostUnavailable, Field(discriminator="source")]


class PullRequestOut(BaseModel):
    url: str
    number: int
    branch: str


class RunOut(BaseModel):
    id: uuid.UUID
    project_id: int
    parent_run_id: uuid.UUID | None  # set on a retry: the run it repeats
    status: RunStatus
    prompt: str
    spec: dict[str, Any] | None
    explicit_paths: list[str]
    attempt_count: int
    attempts: list[AttemptSummary]
    repairs: list[AppliedPatch]  # every patch that changed the spec, in order
    cost: Cost | None
    cost_source: str | None
    error: dict[str, Any] | None
    cancel_requested: bool
    accepted_findings: Approval | None  # set at approval; null if never approved
    pr: PullRequestOut | None  # set when the run is PUBLISHED
    # Processed by a REPLAY_MODE worker: recorded LLM and cost responses, fake PR.
    replay: bool
    created_at: datetime
    updated_at: datetime


class FileOut(BaseModel):
    path: str
    content: str
    sha256: str


class RunFiles(BaseModel):
    attempt: int | None  # null when the run has produced no files yet
    files: list[FileOut]


class RunFindings(BaseModel):
    attempt: int | None  # null when the run has no attempt yet
    # True only if this attempt's scan completed: fmt, init and validate passed and
    # Checkov finished with a readable report. When false, `fixed` and
    # `no_longer_reported` are empty: a missing finding means "not checked".
    validated: bool
    findings: list[Finding]  # `reason` and `decision` as recorded; null before Task 14
    fixed: list[FixedFinding]  # gone in this attempt, linked to the applied patch that fixed it
    no_longer_reported: list[GoneFinding]  # gone, but no applied patch targeted it


class CancelResult(BaseModel):
    status: RunStatus
    cancel_requested: bool


class AcceptanceIn(_Body):
    check_id: str = Field(min_length=1, max_length=200)
    resource: str = Field(max_length=500)
    # Blank is allowed here on purpose: a blank reason means "not accepted", and the
    # endpoint answers 409 naming that finding, like a missing one. Too long is a
    # malformed request in any state, so 422.
    reason: str = Field(max_length=MAX_REASON_CHARS)

    @field_validator("reason", mode="before")
    @classmethod
    def _trim(cls, v: object) -> object:
        # Before the length check, so surrounding spaces never count toward the limit.
        return v.strip() if isinstance(v, str) else v


class ApproveRequest(_Body):
    accepted_findings: list[AcceptanceIn] = Field(default_factory=list, max_length=MAX_ACCEPTANCES)


class ApproveResult(BaseModel):
    status: RunStatus


class RunEventOut(BaseModel):
    """One SSE `data:` line of GET /runs/{id}/events. Not used to serialise the
    stream; it documents the shape in the OpenAPI schema for the frontend types."""

    id: int
    # "created", "status", "parsed", "repair", "repair_stopped", "cost", "cancel_requested", "recovered",
    # "approved", "published", "publish_failed" ("publish_unavailable" in runs from before Task 17),
    # "replay" (REPLAY_MODE worker)
    type: str
    payload: dict[str, Any]
    created_at: datetime
