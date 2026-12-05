"""PR description (app.runs.pr_description): content, cost, escaping and length."""
from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.integrations.infracost import CostEstimate, CostUnavailable
from app.runs.approval import AcceptedFinding, Approval
from app.runs.pr_description import (
    GITHUB_BODY_LIMIT,
    MAX_BODY_CHARS,
    PublishRun,
    build_pr_description,
    code,
    code_block,
)

SPEC = {
    "name": "shop", "environment": "prod",
    "services": [{"name": "api", "port": 8080}],
    "databases": [{"name": "main"}],
    "buckets": [{"name": "uploads", "encryption": False}],
    "assumptions": ["Region us-east-1 because none was given"],
    "unsupported": [{"request": "a Redis cache", "reason": "ElastiCache is not supported"}],
}

ESTIMATE = CostEstimate(currency="USD", monthly_total=Decimal("58.95"), resources=[], free_resources=3,
                        unsupported={}, files_hash="h", infracost_version="0.10.54",
                        estimated_at=datetime(2026, 12, 5, tzinfo=UTC)).model_dump(mode="json")


def accepted(reason="Public by design", check_id="CKV2_AWS_28", resource="aws_lb.api",
             message="Ensure public facing ALB are protected by WAF") -> AcceptedFinding:
    return AcceptedFinding(tool="checkov", check_id=check_id, resource=resource, severity="medium",
                           message=message, reason=reason)


def run(prompt="An API with a database", findings=(), cost=ESTIMATE, spec=SPEC) -> PublishRun:
    return PublishRun(id="0f6c2c1e-0000-4000-8000-000000000001", prompt=prompt, spec=spec,
                      approval=Approval(attempt=2, findings=list(findings)), cost=cost)


# A CommonMark-faithful enough stripper: removes fenced blocks, then inline code
# spans (a run of N backticks closed by exactly N). What is left is what GitHub
# would parse as Markdown and scan for mentions and references.
_FENCE = re.compile(r"^(`{3,})[^\n]*\n.*?^\1`*$", re.S | re.M)
_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.S)


def outside_code(md: str) -> str:
    return _SPAN.sub("", _FENCE.sub("", md))


def test_content():
    md = build_pr_description(run(findings=[accepted()]))
    for expected in [
        "## Summary", "Project: ` shop `", "environment `prod`",
        "Service ` api `: ECS Fargate, port 8080", "Database ` main `: PostgreSQL 16",
        "Bucket ` uploads `: versioned, SSE-S3 default encryption only, private",
        "```text\nAn API with a database\n```",
        "- ` Region us-east-1 because none was given `",
        "- ` a Redis cache `: ` ElastiCache is not supported `",
        "- ` CKV2_AWS_28 ` on ` aws_lb.api ` (medium): ` Ensure public facing ALB are protected by WAF `",
        "  - Reason: ` Public by design `",
        "Estimated **58.95 ` USD ` per month** (Infracost estimate, list prices, "
        "excludes usage-based charges).",
    ]:
        assert expected in md, expected
    assert "more accepted finding" not in md


def test_no_findings_and_no_assumptions_say_so():
    md = build_pr_description(run(spec={"name": "xy", "buckets": [{"name": "bk"}]}))
    assert "## Assumptions\n\nNone." in md and "## Not included (unsupported)\n\nNone." in md
    assert "No open findings needed acceptance." in md


@pytest.mark.parametrize("cost,expected", [
    (None, "Cost unavailable."),
    (CostUnavailable(reason="no_api_key", message="INFRACOST_API_KEY is not set").model_dump(mode="json"),
     "Cost unavailable (` no_api_key `)."),
    ({"garbage": True}, "Cost unavailable."),
])
def test_cost_unavailable(cost, expected):
    md = build_pr_description(run(cost=cost))
    assert f"## Cost\n\n{expected}\n" in md and "per month" not in md


INJECTIONS = [
    "@octocat please look",
    "[click](https://evil.example)",
    "![x](https://evil.example/a.png)",
    "<img src=x onerror=alert(1)>",
    "<!-- hidden --> <details><summary>x</summary></details>",
    "fixes #1 and owner/repo#2",
    "https://evil.example autolink",
    "a ` b `` c ``` d",  # every backtick run length
    "`starts and ends with a backtick`",
    "line one\n# heading\n- [x](y)",  # a newline must not start new Markdown
    "‮evil‬ reversed",
]


@pytest.mark.parametrize("text", INJECTIONS)
def test_user_text_never_escapes_code(text):
    md = build_pr_description(run(prompt=text, findings=[accepted(reason=text, resource=text, message=text)],
                                  spec={**SPEC, "assumptions": [text],
                                        "unsupported": [{"request": text, "reason": text}]}))
    rest = outside_code(md)
    for bad in ("@", "](", "<", "#1", "evil", "‮"):
        assert bad not in rest, (bad, rest)


def test_stripper_catches_unescaped_text():
    # failing input: the same strings outside code are caught by the check above
    rest = outside_code("Reason: @octocat [x](y) <b> #1 ` safe `")
    assert "@octocat" in rest and "](" in rest and "safe" not in rest


@pytest.mark.parametrize("text", INJECTIONS)
def test_code_span_round_trips(text):
    span = code(text)
    m = _SPAN.fullmatch(span)  # one span from end to end: the text did not close it early
    assert m is not None, span
    # CommonMark strips one space from each end, giving back the text (newlines as spaces)
    assert m.group(2)[1:-1] == text.replace("\n", " ").replace("\u202e", "").replace("\u202c", "")
    assert "\n" not in span


def test_prompt_cannot_close_its_fence():
    block = code_block("before\n```\n@octocat [x](y)\n````\nafter", 4000)
    assert block.startswith("`````text\n") and block.endswith("\n`````")
    assert outside_code(block) == ""


def test_worst_case_stays_under_githubs_limit_and_says_what_it_left_out():
    reason = ("`" * 3 + "r" * 97) * 5  # 500 characters with backtick runs
    findings = [accepted(reason=reason, check_id=f"CKV_AWS_{i}", resource=f"aws_s3_bucket.b{i}" * 10,
                         message="m" * 300) for i in range(200)]
    spec = {**SPEC, "assumptions": ["a" * 300] * 20,
            "unsupported": [{"request": "q" * 300, "reason": "w" * 300}] * 20}
    md = build_pr_description(run(prompt=("p" * 99 + "`") * 40 + "x" * 5000, findings=findings, spec=spec))

    assert len(md) <= MAX_BODY_CHARS < GITHUB_BODY_LIMIT
    shown = md.count("\n  - Reason: ")
    assert 0 < shown < 200
    assert f"\n{200 - shown} more accepted findings not shown; see the run in InfraPilot" in md
    assert "(Request shortened to its first 4,000 characters.)" in md
    assert "## Cost" in md and "Estimated **58.95" in md  # the tail is never dropped
    # nothing was cut inside a span or fence: every reason line holds a whole span
    for line in md.splitlines():
        if line.startswith("  - Reason: "):
            assert _SPAN.fullmatch(line.removeprefix("  - Reason: ")), line
    assert "r" * 97 not in outside_code(md)


def test_all_fit_when_short():
    md = build_pr_description(run(findings=[accepted(check_id=f"C{i}") for i in range(200)]))
    assert md.count("\n  - Reason: ") == 200 and "not shown" not in md


def test_every_limit_near_the_boundary_is_respected(monkeypatch):
    # Covers the step where not even the first finding fits but the note must:
    # for each limit, the text fits, lines are whole, and shown + "N more" = all.
    findings = [accepted(check_id=f"C{i}", reason="r" * 40) for i in range(12)]
    full = build_pr_description(run(findings=findings))
    import app.runs.pr_description as prd
    note = len("\n12 more accepted findings not shown; see the run in InfraPilot for the full list.")
    base = len(full) - sum(len(prd._accepted_line(f)) + 1 for f in findings) + 1
    for limit in range(base + note, len(full) + 2):
        monkeypatch.setattr(prd, "MAX_BODY_CHARS", limit)
        md = build_pr_description(run(findings=findings))
        assert len(md) <= limit, limit
        shown = md.count("\n  - Reason: ")
        if shown < 12:
            assert f"\n{12 - shown} more accepted finding" in md, limit
        else:
            assert md == full
        for line in md.splitlines():
            if line.startswith("  - Reason: "):
                assert line == "  - Reason: ` " + "r" * 40 + " `"
    monkeypatch.setattr(prd, "MAX_BODY_CHARS", base + note)
    assert build_pr_description(run(findings=findings)).count("\n  - Reason: ") == 0  # note only


def test_an_approval_is_required():
    # NULL accepted_findings (never approved, or lost in a downgrade) is not "nothing to accept"
    with pytest.raises(TypeError):
        PublishRun(id="x", prompt="p", spec=SPEC, cost=None)  # type: ignore[call-arg]
