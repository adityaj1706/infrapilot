"""The pull request body for an approved run (used by steps.publishing). Pure.

Escaping: every piece of text a user or the LLM wrote (prompt, names,
assumptions, unsupported asks, accepted reasons, finding messages) is put
inside code: an inline code span, or a fenced block for the prompt. Inside
code, CommonMark shows text literally (no links, images or HTML), and
GitHub's mention (@user) and reference (#123) linking skips code elements.
Backslash escapes are not enough: GitHub still turns `\\@user` into a
mention (checked with `gh api markdown`, 2026-12-05). The span or fence is
always one backtick longer than the longest backtick run in the text, so
the text cannot close it.

Length: GitHub refuses bodies over 65,536 characters. The body is kept
under MAX_BODY_CHARS by clipping each value BEFORE it is wrapped in code
(so no cut ever lands inside a span or fence) and by listing accepted
findings only while they fit, followed by a plain note of how many are not
shown.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from app.integrations.infracost import CostEstimate, CostUnavailable
from app.runs.approval import AcceptedFinding, Approval
from app.spec.models import InfraSpec

GITHUB_BODY_LIMIT = 65_536
MAX_BODY_CHARS = 60_000  # margin under GitHub's limit
MAX_PROMPT_CHARS = 4_000  # the API's prompt limit; longer stored prompts are clipped
MAX_VALUE_CHARS = 600  # any one inline value (reasons are at most 500 at the API)

# Bidirectional overrides and isolates can make text read differently than it is.
_BIDI = dict.fromkeys(map(ord, "‪‫‬‭‮⁦⁧⁨⁩"))
_BACKTICKS = re.compile(r"`+")


@dataclass(frozen=True)
class PublishRun:
    """The run fields the description is built from.

    `approval` is required: a NULL or unreadable `runs.accepted_findings` (for example
    after a downgrade to 0001 and back) means "not approved", never "nothing to accept".
    The caller (steps.publishing) refuses to publish then, or when `approval.attempt` is not
    the run's latest attempt, instead of building a description without the reasons.
    """

    id: str
    prompt: str
    spec: dict[str, Any]
    approval: Approval
    cost: dict[str, Any] | None  # runs.cost as stored


def _clean(text: str, *, keep_newlines: bool) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").translate(_BIDI)
    out = []
    for ch in text:
        if ch == "\n" and keep_newlines:
            out.append(ch)
        elif ch in "\n\t":
            out.append(" ")
        elif unicodedata.category(ch) != "Cc":
            out.append(ch)
    return "".join(out)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _fence_for(text: str, minimum: int) -> str:
    longest = max((len(m) for m in _BACKTICKS.findall(text)), default=0)
    return "`" * max(minimum, longest + 1)


def code(text: str, limit: int = MAX_VALUE_CHARS) -> str:
    """User text as an inline code span: shown literally, on one line."""
    text = _clip(_clean(text, keep_newlines=False).strip(), limit)
    if not text:
        return "(empty)"
    fence = _fence_for(text, 1)
    # One space inside each end: CommonMark strips exactly one from each side, so
    # text starting or ending with a backtick cannot merge with the fence.
    return f"{fence} {text} {fence}"


def code_block(text: str, limit: int) -> str:
    """User text as a fenced code block: shown literally, line breaks kept."""
    text = _clip(_clean(text, keep_newlines=True).strip("\n"), limit)
    fence = _fence_for(text, 3)
    return f"{fence}text\n{text}\n{fence}"


def summary_lines(spec: InfraSpec) -> list[str]:
    lines = [f"- Project: {code(spec.name)}, region `{spec.region}`, environment `{spec.environment}`",
             f"- Network: one VPC, NAT gateway `{spec.network.nat_gateway}`"]
    for s in spec.services:
        a = s.autoscaling
        lines.append(f"- Service {code(s.name)}: ECS Fargate, port {s.port}, {s.cpu} CPU / {s.memory} MiB, "
                     f"{'public' if s.public else 'internal'} load balancer, {a.min}-{a.max} tasks")
    for d in spec.databases:
        lines.append(f"- Database {code(d.name)}: PostgreSQL {d.engine_version}, `{d.instance_class}`, "
                     f"{d.storage_gb} GB, {'Multi-AZ' if d.multi_az else 'single AZ'}, "
                     f"backups {d.backup_days} days")
    for b in spec.buckets:
        flags = [("versioned" if b.versioning else "not versioned"),
                 ("encrypted" if b.encryption else "SSE-S3 default encryption only"),
                 ("public read" if b.public_read else "private")]
        lines.append(f"- Bucket {code(b.name)}: {', '.join(flags)}")
    return lines


def cost_line(raw: dict[str, Any] | None) -> str:
    if raw is not None:
        try:
            est = CostEstimate.model_validate(raw)
            return (f"Estimated **{est.monthly_total} {code(est.currency, 10)} per month** "
                    "(Infracost estimate, list prices, excludes usage-based charges).")
        except ValidationError:
            pass
        try:
            return f"Cost unavailable ({code(CostUnavailable.model_validate(raw).reason, 40)})."
        except ValidationError:
            pass
    return "Cost unavailable."


def accepted_line(f: AcceptedFinding) -> str:
    severity = f.severity if f.severity in ("low", "medium", "high") else "unknown"
    return (f"- {code(f.check_id, 100)} on {code(f.resource, 200)} ({severity}): "
            f"{code(f.message, 300)}\n  - Reason: {code(f.reason)}")


def _omitted(n: int) -> str:
    return (f"\n{n} more accepted finding{'s' if n != 1 else ''} not shown; "
            "see the run in InfraPilot for the full list.")


def build_pr_description(run: PublishRun) -> str:
    spec = InfraSpec.model_validate(run.spec)
    head = ["## Summary", "", *summary_lines(spec), "", "## Request", "",
            code_block(run.prompt, MAX_PROMPT_CHARS)]
    if len(_clean(run.prompt, keep_newlines=True).strip("\n")) > MAX_PROMPT_CHARS:
        head += ["", f"(Request shortened to its first {MAX_PROMPT_CHARS:,} characters.)"]
    head += ["", "## Assumptions", ""]
    head += [f"- {code(a, 300)}" for a in spec.assumptions] or ["None."]
    head += ["", "## Not included (unsupported)", ""]
    head += [f"- {code(u.request, 300)}: {code(u.reason, 300)}" for u in spec.unsupported] or ["None."]
    head += ["", "## Accepted findings", ""]

    tail = ["", "## Cost", "", cost_line(run.cost), "", f"Generated by InfraPilot from run `{run.id}`.", ""]

    accepted = run.approval.findings
    body = "\n".join(head) + "\n"
    end = "\n" + "\n".join(tail)
    if not accepted:
        return body + "No open findings needed acceptance." + end

    items: list[str] = []
    used = len(body) + len(end)
    for i, f in enumerate(accepted):
        line = accepted_line(f)
        # Room for this line, its newline, and the "N more" note if any remain after it.
        note = len(_omitted(len(accepted) - i - 1)) if i + 1 < len(accepted) else 0
        if used + len(line) + 1 + note > MAX_BODY_CHARS:
            break
        items.append(line)
        used += len(line) + 1
    shown = "\n".join(items)
    if (rest := len(accepted) - len(items)) > 0:
        shown += _omitted(rest)
    return body + shown + end
