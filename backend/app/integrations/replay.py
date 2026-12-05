"""Replay mode (REPLAY_MODE=1): recorded responses instead of external services.

For demos without network or keys. The worker wires three replacements and
keeps everything else real (the parser's validation, the sandbox, the repair
loop, the approval gate):

  parse     the real parser over a FakeLLMClient that returns a recorded Gemini
            answer (recorded/spec.json), so the LLM output is still validated
            against InfraSpec exactly as in a real run (invariant 1).
  estimate  a recorded Infracost v0.10 report (recorded/infracost.json) through
            the real parse_output, dated when it was recorded, with the CLI version
            tagged `+replay`. The cost cache matches the version exactly, so a real
            run is never served a replayed price.
  publish   a fake publisher: no network call, a PR URL on `replay.invalid`
            (.invalid is reserved and never resolves, RFC 2606).

Every replayed run gets a `replay` event at QUEUED -> PARSING, and the API
reports `replay: true`, so the UI labels it. How the files were recorded:
recorded/README.md.
"""
from __future__ import annotations

import functools
import json
from datetime import datetime
from pathlib import Path

from app.core.settings import Settings
from app.integrations.github import PublishRequest, PullRequest
from app.integrations.infracost import INFRACOST_VERSION, CostEstimate, files_hash, parse_output
from app.integrations.llm import FakeLLMClient
from app.runs.steps import ParseFn
from app.spec.parser import parse_prompt_detailed

RECORDED = Path(__file__).with_name("recorded")
REPLAY_MODEL = "replay"  # the model named in the run's `parsed` event
REPLAY_MESSAGE = "Replay mode: recorded responses"
REPLAY_PR_BASE = "https://replay.invalid"
# Stored as the estimate's infracost_version: part of the cost cache key (steps._cached_estimate).
REPLAY_INFRACOST_VERSION = f"{INFRACOST_VERSION}+replay"


def replay_conflicts(settings: Settings) -> list[str]:
    """Settings that could make a replay worker publish for real. Empty = safe to start.

    Replay never uses the token (its publisher is fake), but a set token means the
    operator may believe this worker publishes; refusing beats surprising them,
    and keeps a later change to the wiring from publishing a recorded run."""
    token = settings.github_token
    if token is not None and token.get_secret_value().strip():
        return ["GITHUB_TOKEN"]
    return []


def _metadata() -> dict[str, str]:
    return json.loads((RECORDED / "metadata.json").read_text(encoding="utf-8"))


def recorded_at() -> datetime:
    """When the Infracost report was recorded: the estimate's date, so the Cost tab
    does not present an old price as new."""
    return datetime.fromisoformat(_metadata()["infracost_recorded_at"])


def make_replay_parse(deadline_s: float) -> ParseFn:
    spec_text = (RECORDED / "spec.json").read_text(encoding="utf-8")
    client = FakeLLMClient(default=spec_text, model=REPLAY_MODEL)
    return functools.partial(parse_prompt_detailed, client=client, fallback=None, deadline_s=deadline_s)


def replay_estimate(files: dict[str, str], run_id: str | None = None) -> CostEstimate:
    """The recorded report, keyed on these files (so the run shows which files it priced)."""
    raw = (RECORDED / "infracost.json").read_bytes()
    est = parse_output(raw, files_hash=files_hash(files), estimated_at=recorded_at())
    return est.model_copy(update={"infracost_version": REPLAY_INFRACOST_VERSION})


def replay_publish(req: PublishRequest) -> PullRequest:
    """No GitHub call. The URL cannot be mistaken for a real pull request."""
    return PullRequest(url=f"{REPLAY_PR_BASE}/{req.repo}/pull/1", number=1, branch=req.branch)

