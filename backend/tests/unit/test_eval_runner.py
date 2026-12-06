"""The eval runner (`make eval`, evals/run.py) end to end with a fake LLM client.

`make eval` never runs in CI (it needs a key and spends free-tier calls), so a
change to the LLM client interface could break it unnoticed until someone ran
it by hand. These tests run its real `main()` (call budget, CappedClient,
parse_prompt, scoring, the saved results file) with only the client swapped:
no key, no network, no spacing.
"""
from __future__ import annotations

import json

import pytest

from app.core.settings import Settings
from app.integrations.llm import FakeLLMClient
from app.runs.steps import DEMO_SPEC
from evals import run

N_CASES = len(json.loads(run.CASES.read_text()))


@pytest.fixture
def eval_env(monkeypatch, tmp_path):
    """main() as `make eval` runs it, minus the network: Gemini settings with a dummy key
    (never read from .env), the fake client in place of Gemini, results in tmp_path."""
    settings = Settings(_env_file=None, database_url="postgresql://unused", llm_provider="gemini",
                        llm_api_key="dummy", llm_model="fake-eval")
    fake = FakeLLMClient(default=json.dumps(DEMO_SPEC), model="fake-eval")
    monkeypatch.setattr(run, "get_settings", lambda: settings)
    monkeypatch.setattr(run, "make_clients", lambda s: (fake, None))
    monkeypatch.setattr(run, "CALL_SPACING_S", 0.0)
    monkeypatch.setattr(run, "RESULTS", tmp_path / "results")
    return fake, tmp_path / "results"


def _saved(results_dir) -> dict:
    files = list(results_dir.glob("*.json"))
    assert len(files) == 1
    return json.loads(files[0].read_text())


def test_eval_runs_every_case_through_the_parser(eval_env, capsys):
    fake, results_dir = eval_env

    assert run.main() == 0

    saved = _saved(results_dir)
    # Every case reached the scorer: a client the parser cannot use (e.g. a wrapper
    # missing an LLMClient attribute) would crash main() or record an error here.
    assert [c["error"] for c in saved["cases"]] == [None] * N_CASES
    assert len(fake.calls) == N_CASES == saved["calls"]
    assert saved["model"] == "fake-eval"
    # DEMO_SPEC is not the right answer to most cases, so the scores are low but real.
    assert 0 < saved["overall"]["passed"] < saved["overall"]["total"]
    assert "overall" in capsys.readouterr().out


def test_call_cap_stops_cases_past_it(eval_env, monkeypatch):
    fake, results_dir = eval_env
    monkeypatch.setattr(run, "MAX_CALLS", 3)

    assert run.main() == 0

    cases = _saved(results_dir)["cases"]
    assert [c["error"] for c in cases[:3]] == [None] * 3
    # Past the cap the budget refuses before calling: the case fails, the client is not called.
    assert all(c["error"] and "LLMUnavailable" in c["error"] for c in cases[3:])
    assert len(fake.calls) == 3
