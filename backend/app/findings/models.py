"""One shape for every tool's output, so repair logic never parses raw text."""
from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict


class FindingClass(StrEnum):
    INTERNAL = "internal"  # our template is wrong: fail the run, never repair
    AUTO_FIX = "auto_fix"  # rule table has a spec patch
    LLM_FIX = "llm_fix"  # no rule; LLM may propose a tunable patch (P1)
    NEEDS_USER = "needs_user"  # cost or requirement trade-off
    ACCEPTED_BASELINE = "accepted_baseline"  # documented skip


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: Literal["terraform_fmt", "terraform_validate", "tflint", "checkov"]
    check_id: str
    severity: Literal["low", "medium", "high"] = "medium"
    resource: str = ""
    file: str = ""
    message: str = ""
    finding_class: FindingClass

    @property
    def key(self) -> str:
        """Identity of a finding across attempts."""
        return f"{self.tool}:{self.check_id}:{self.resource}"


def fingerprint(findings: list[Finding]) -> frozenset[str]:
    return frozenset(f.key for f in findings)


def fixable(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.finding_class in (FindingClass.AUTO_FIX, FindingClass.LLM_FIX)]


def made_progress(before: list[Finding], after: list[Finding]) -> bool:
    """A repair attempt counts only if it left fewer fixable findings."""
    return len(fixable(after)) < len(fixable(before))
