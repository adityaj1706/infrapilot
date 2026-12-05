"""Replay mode: recorded responses and the fake publisher (app.integrations.replay)."""
from __future__ import annotations

import json
from urllib.parse import urlsplit

import pytest

from app.core.settings import Settings
from app.integrations.github import PublishRequest
from app.integrations.infracost import INFRACOST_VERSION, files_hash
from app.integrations.replay import (
    RECORDED,
    REPLAY_MODEL,
    make_replay_parse,
    recorded_at,
    replay_conflicts,
    replay_estimate,
    replay_publish,
)
from app.spec.models import InfraSpec
from app.terraform.renderer import render


def settings(**kw) -> Settings:
    return Settings(_env_file=None, database_url="postgresql://unused", **kw)


@pytest.mark.parametrize("token,conflicts", [
    (None, []), ("", []), ("  ", []), ("ghp_x", ["GITHUB_TOKEN"]),
])
def test_only_a_github_token_conflicts(token, conflicts):
    # LLM and Infracost keys are ignored, not refused: replay never calls those services.
    s = settings(github_token=token, llm_api_key="k", infracost_api_key="ico-k", replay_mode=True)
    assert replay_conflicts(s) == conflicts


def test_the_recorded_answer_goes_through_the_real_parser():
    parsed = make_replay_parse(deadline_s=5)("the prompt is ignored")
    assert parsed.model == REPLAY_MODEL and parsed.fallback is False
    raw = json.loads((RECORDED / "spec.json").read_text())
    assert parsed.spec == InfraSpec.model_validate(raw)
    assert parsed.spec.has_components  # so a replayed run gets past PARSING


def test_the_recorded_estimate_is_keyed_on_the_run_files_and_dated_when_recorded():
    files = render(make_replay_parse(deadline_s=5)("x").spec)
    est = replay_estimate(files, "run")
    assert est.files_hash == files_hash(files)
    assert est.estimated_at == recorded_at()
    assert str(est.monthly_total) == "29.11"  # the recorded report, not a fresh price


def test_a_recorded_estimate_never_matches_the_cost_cache_key():
    """estimating() reuses a stored estimate with the same files_hash AND
    infracost_version == INFRACOST_VERSION. The replay tag breaks the second
    match at any age, so a real run is never served a replayed price."""
    est = replay_estimate({"main.tf": ""}, None)
    assert est.infracost_version != INFRACOST_VERSION
    assert est.infracost_version.startswith(INFRACOST_VERSION) and est.infracost_version.endswith("+replay")


def test_the_fake_pull_request_cannot_be_mistaken_for_a_real_one():
    req = PublishRequest(repo="acme/infra", branch="infrapilot/run-abc", folder="infra/x-1",
                         files={}, title="t", message="m", body="b")
    pr = replay_publish(req)
    host = urlsplit(pr.url).hostname or ""
    assert host.endswith(".invalid")  # RFC 2606: reserved, never resolves
    assert "github.com" not in pr.url and pr.branch == req.branch
