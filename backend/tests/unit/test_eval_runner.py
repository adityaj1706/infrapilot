"""The eval runner (`make eval`, evals/run.py) end to end with a fake LLM client.

`make eval` never runs in CI (it needs a key and spends free-tier calls), so a
change to the LLM client interface could break it unnoticed until someone ran
it by hand. These tests run its real `main()` (call budget, CappedClient, the
parser, scoring, the saved results file) with the client and the clock swapped:
no key, no network, no real waiting.
"""
from __future__ import annotations

import functools
import json

import pytest

from app.core.settings import Settings
from app.integrations.llm import FakeLLMClient, LLMTransientError
from app.runs.steps import DEMO_SPEC
from evals import run

N_CASES = len(json.loads(run.CASES.read_text()))
SPEC = json.dumps(DEMO_SPEC)


class FakeTime:
    """A clock that only moves when something sleeps on it."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def fake_time(monkeypatch) -> FakeTime:
    t = FakeTime()
    monkeypatch.setattr(run, "CallBudget", functools.partial(run.CallBudget, clock=t.clock, sleep=t.sleep))
    monkeypatch.delenv("EVAL_SPACING_S", raising=False)
    return t


@pytest.fixture
def eval_env(monkeypatch, tmp_path, fake_time):
    """main() as `make eval` runs it, minus the network: Gemini settings with a dummy key
    (never read from .env), a fake client in place of Gemini, results in tmp_path.
    Returns a function that installs a client with the given script."""
    settings = Settings(_env_file=None, database_url="postgresql://unused", llm_provider="gemini",
                        llm_api_key="dummy", llm_model="fake-eval", llm_deadline_s=60.0)
    monkeypatch.setattr(run, "get_settings", lambda: settings)
    monkeypatch.setattr(run, "RESULTS", tmp_path / "results")

    def install(script=()) -> FakeLLMClient:
        fake = FakeLLMClient(script=script, default=SPEC, model="fake-eval")
        monkeypatch.setattr(run, "make_clients", lambda s: (fake, None))
        return fake

    return install


def _saved(tmp_path) -> dict:
    files = list((tmp_path / "results").glob("*.json"))
    assert len(files) == 1
    return json.loads(files[0].read_text())


def test_eval_runs_every_case_through_the_parser(eval_env, tmp_path, capsys):
    fake = eval_env()

    assert run.main() == 0

    saved = _saved(tmp_path)
    # Every case reached the scorer: a client the parser cannot use (e.g. a wrapper
    # missing an LLMClient attribute) would crash main() or record an error here.
    assert all(c["status"] in ("ok", "fail") and c["error"] is None for c in saved["cases"])
    assert [c["model"] for c in saved["cases"]] == ["fake-eval"] * N_CASES
    assert len(fake.calls) == N_CASES == saved["calls"]
    assert saved["accuracy"]["cases_completed"] == N_CASES
    assert saved["not_run"] == {"count": 0, "cases": []}
    # DEMO_SPEC is not the right answer to most cases, so the scores are low but real.
    assert 0 < saved["accuracy"]["passed"] < saved["accuracy"]["total"]
    out = capsys.readouterr().out
    assert "accuracy" in out and "NOT RUN" not in out


def test_cases_past_the_call_cap_are_not_run_and_not_scored(eval_env, tmp_path, monkeypatch, capsys):
    fake = eval_env()
    monkeypatch.setattr(run, "MAX_CALLS", 3)

    assert run.main() == 0

    saved = _saved(tmp_path)
    ran, skipped = saved["cases"][:3], saved["cases"][3:]
    assert [c["status"] for c in skipped] == ["not_run"] * (N_CASES - 3)
    assert {c["reason"] for c in skipped} == {"call cap of 3 reached"}
    # Past the cap the budget refuses before calling.
    assert len(fake.calls) == 3
    # Accuracy covers only the three that ran: a skipped case adds no checks at all.
    assert saved["accuracy"]["total"] == sum(c["total"] for c in ran)
    assert saved["accuracy"]["cases_completed"] == 3
    assert saved["not_run"] == {"count": N_CASES - 3, "cases": [c["id"] for c in skipped]}
    out = capsys.readouterr().out
    assert f"NOT RUN: {N_CASES - 3} of {N_CASES}" in out
    assert "over 3 completed case(s)" in out


def test_rate_limited_case_is_not_run_with_its_reason(eval_env, tmp_path):
    # The first case gets 429 on all three attempts (no fallback): LLMUnavailable.
    eval_env(script=[LLMTransientError(429)] * 3)

    assert run.main() == 0

    saved = _saved(tmp_path)
    first = saved["cases"][0]
    assert first["status"] == "not_run"
    assert "429" in first["reason"] and first["calls"] == 3
    assert saved["not_run"]["cases"] == [first["id"]]
    assert saved["accuracy"]["cases_completed"] == N_CASES - 1
    assert saved["accuracy"]["total"] == sum(c["total"] for c in saved["cases"][1:])


def test_invalid_output_twice_is_a_scored_failure_not_a_skip(eval_env, tmp_path):
    # The model answered (badly) twice: that is an accuracy result, not a missing one.
    eval_env(script=["{}", "{}"])

    assert run.main() == 0

    saved = _saved(tmp_path)
    first = saved["cases"][0]
    assert first["status"] == "fail" and first["passed"] == 0 and first["total"] > 0
    assert first["error"].startswith("LLMInvalidOutput")
    assert saved["not_run"]["count"] == 0
    assert saved["accuracy"]["total"] == sum(c["total"] for c in saved["cases"])


def test_spacing_defaults_to_12_s_between_calls(eval_env, fake_time, tmp_path):
    eval_env()

    assert run.main() == 0

    assert _saved(tmp_path)["spacing_s"] == run.DEFAULT_SPACING_S == 12.0
    # No wait before the first call; then each call starts 12 s after the previous one.
    assert fake_time.sleeps == [pytest.approx(12.0)] * (N_CASES - 1)


def test_spacing_from_eval_spacing_s(eval_env, fake_time, tmp_path, monkeypatch):
    eval_env()
    monkeypatch.setenv("EVAL_SPACING_S", "3.5")

    assert run.main() == 0

    assert _saved(tmp_path)["spacing_s"] == 3.5
    assert fake_time.sleeps == [pytest.approx(3.5)] * (N_CASES - 1)


@pytest.mark.parametrize("bad", ["abc", "-1", "nan"])
def test_bad_eval_spacing_s_stops_before_any_call(eval_env, tmp_path, monkeypatch, capsys, bad):
    fake = eval_env()
    monkeypatch.setenv("EVAL_SPACING_S", bad)

    assert run.main() == 2

    assert fake.calls == []
    assert "EVAL_SPACING_S" in capsys.readouterr().out
    assert not (tmp_path / "results").exists()


def test_spacing_waits_do_not_use_up_the_parse_deadline(eval_env, tmp_path, monkeypatch):
    # 100 s between calls, 60 s deadline. Case 2's first answer is invalid, so it needs a
    # re-ask; the parser checks the deadline before it. If the 100 s wait before case 2's
    # first call counted, the re-ask would be past the deadline and the case would not run.
    monkeypatch.setenv("EVAL_SPACING_S", "100")
    eval_env(script=[SPEC, "{}"])

    assert run.main() == 0

    saved = _saved(tmp_path)
    assert saved["not_run"]["count"] == 0
    assert saved["cases"][1]["calls"] == 2 and saved["cases"][1]["error"] is None


def test_call_budget_clock_leaves_out_spacing_waits():
    t = FakeTime()
    budget = run.CallBudget(5, 10.0, clock=t.clock, sleep=t.sleep)
    start = budget.clock()
    budget.take()
    t.now += 2.0  # the call itself
    budget.take()  # waits 8 s
    assert t.sleeps == [8.0]
    assert budget.clock() - start == pytest.approx(2.0)
