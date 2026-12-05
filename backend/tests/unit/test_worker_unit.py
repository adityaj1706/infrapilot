"""Worker pieces that need no database or Docker: stub, outcome rules, heartbeat
thread, labels, config checks, idle wait, log format."""
import json
import logging
import threading
import time
import types
from datetime import timedelta

import pytest

from app.core.logging import JsonFormatter
from app.core.settings import Settings
from app.integrations.github import GitHubPublisher, not_configured
from app.runs import worker as worker_mod
from app.runs.steps import DEMO_SPEC, parse_stub
from app.runs.worker import Heartbeat, Worker
from app.sandbox import runner
from app.sandbox.outcome import failure
from app.sandbox.runner import SandboxResult, StepResult
from app.spec.models import InfraSpec
from app.terraform.renderer import render

CHECKOV_OK = json.dumps({"summary": {"passed": 3, "failed": 1, "parsing_errors": 0}})
RUN_ID = "0b7c6f1e-0000-4000-8000-000000000001"


def step(name, exit_code=0, stdout="", timed_out=False):
    return StepResult(name=name, exit_code=exit_code, timed_out=timed_out, duration_ms=1,
                      stdout=stdout, stderr="")


def result(*steps, **flags):
    return SandboxResult(schema_version=1, steps=list(steps), **flags)


def passing(**over):
    steps = {"fmt": step("fmt"), "init": step("init"), "validate": step("validate"),
             "checkov": step("checkov", 1, CHECKOV_OK)}
    steps.update(over)
    return result(*[s for s in steps.values() if s is not None])


# --- parse stub ---------------------------------------------------------------

@pytest.mark.parametrize("prompt", ["", "a database please", json.dumps({"name": "other"})])
def test_parse_stub_always_returns_the_demo_spec(prompt):
    assert parse_stub(prompt) == InfraSpec.model_validate(DEMO_SPEC)


def test_demo_spec_renders():
    assert set(render(parse_stub("x"))) == {"versions.tf", "providers.tf", "network.tf", "storage.tf",
                                           "outputs.tf"}


# --- sandbox outcome ------------------------------------------------------------

def test_findings_alone_are_not_a_failure():
    assert failure(passing()) is None


@pytest.mark.parametrize(
    "res,cls",
    [
        (passing(fmt=step("fmt", 3)), "internal"),
        (passing(validate=step("validate", 1)), "internal"),
        (passing(init=None, validate=None, checkov=None), "internal"),  # init missing
        (result(timed_out=True), "sandbox_timeout"),
        (passing(init=step("init", -9, timed_out=True)), "sandbox_timeout"),
        (passing().model_copy(update={"oom_killed": True}), "sandbox_oom"),
        (passing(checkov=step("checkov", 2)), "sandbox_error"),
        (passing(checkov=step("checkov", 0, "not json")), "sandbox_error"),
        (passing(checkov=step("checkov", 1, CHECKOV_OK, timed_out=True)), "sandbox_error"),
        (passing(checkov=None), "sandbox_error"),
        (passing().model_copy(update={"disk_full": True}), "sandbox_disk_full"),
        # A tool that failed because the area filled up is not our template bug.
        (result(step("fmt"), step("init", 1)).model_copy(update={"disk_full": True}), "sandbox_disk_full"),
        (result(step("unpack", 1)), "sandbox_error"),
    ],
    ids=["fmt", "validate", "init-missing", "run-timeout", "step-timeout", "oom", "checkov-crash",
         "checkov-garbage", "checkov-timeout", "checkov-missing", "disk-full", "disk-full-init-failed",
         "unpack-failed"],
)
def test_failure_classes(res, cls):
    assert failure(res)[0] == cls


def test_disk_full_message_names_the_areas_and_sizes():
    msg = failure(passing().model_copy(update={"disk_full": True}))[1]
    assert msg == "the sandbox ran out of writable space (/work 32 MiB, /tmp 32 MiB) and stopped"


# --- labels -------------------------------------------------------------------------

def test_labels_carry_the_run_id():
    assert runner.container_labels(RUN_ID) == {"infrapilot.sandbox": "1", "infrapilot.run_id": RUN_ID}
    assert runner.container_labels(None) == {"infrapilot.sandbox": "1"}


def test_malformed_run_id_is_not_used_as_a_label():
    with pytest.raises(ValueError):
        runner.container_labels("x; rm -rf /")


def test_run_sandbox_creates_the_container_with_labels(monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    class Containers:
        def create(self, **kwargs):
            seen.update(kwargs)
            raise Stop

    class Client:
        containers = Containers()

        def close(self):
            pass

    monkeypatch.setattr(runner.docker, "from_env", Client)
    with pytest.raises(Stop):
        runner.run_sandbox({"main.tf": ""}, 5, RUN_ID)
    assert seen["labels"] == {"infrapilot.sandbox": "1", "infrapilot.run_id": RUN_ID}
    assert seen["network_mode"] == "none"  # labels are added to, not replacing, the fixed settings


# --- heartbeat thread ------------------------------------------------------------

class CountingHeartbeat(Heartbeat):
    def __init__(self, interval, results=None):
        super().__init__(engine=None, run_id="r", worker_id="w", interval=interval)
        self.beats = 0
        self.results = results

    def beat(self):
        self.beats += 1
        return True if self.results is None else self.results.pop(0)


def test_heartbeat_ticks_while_main_thread_blocks_and_stops():
    hb = CountingHeartbeat(0.02)
    hb.start()
    time.sleep(0.2)  # stands in for a blocking sandbox call
    hb.stop()
    assert hb.beats >= 3
    assert not hb.alive
    after = hb.beats
    time.sleep(0.1)
    assert hb.beats == after


def test_heartbeat_marks_lost_and_exits_when_lease_is_gone():
    hb = CountingHeartbeat(0.01, results=[True, False])
    hb.start()
    hb._thread.join(timeout=2)
    assert hb.lost and not hb.alive and hb.beats == 2


# --- config and idle wait ----------------------------------------------------------

def no_publish(req):
    raise AssertionError("not called")


@pytest.mark.parametrize(
    "kw",
    [{"heartbeat_s": 61, "stale_after_s": 180}, {"idle_s": 0}, {"stale_after_s": -1}, {"max_recoveries": -1}],
)
def test_bad_worker_config_rejected(kw):
    with pytest.raises(ValueError):
        Worker(engine=None, parse=parse_stub, publish=no_publish, **kw)


def test_idle_wait_uses_configured_interval(monkeypatch):
    w = Worker(engine=None, parse=parse_stub, publish=no_publish, idle_s=0.25)
    monkeypatch.setattr(w, "run_once", lambda: False)
    waits = []

    class Stop(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            if len(waits) == 2:
                self.set()
            return self.is_set()

    w.run_forever(Stop())
    assert waits == [0.25, 0.25]


def test_no_idle_wait_after_work(monkeypatch):
    w = Worker(engine=None, parse=parse_stub, publish=no_publish, idle_s=5)
    calls = iter([True, True, False])
    monkeypatch.setattr(w, "run_once", lambda: next(calls))
    waits = []

    class Stop(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            self.set()
            return True

    w.run_forever(Stop())
    assert waits == [5]  # only after the empty claim


def test_cli_flags_reach_the_worker(monkeypatch):
    seen = {}

    class FakeWorker:
        def __init__(self, engine, **kw):
            seen.update(kw)

        def run_forever(self, stop):
            pass

    class FakeEngine:
        def dispose(self):
            pass

    def parse(prompt):
        raise AssertionError("not called")

    monkeypatch.setattr(worker_mod, "Worker", FakeWorker)
    # No DATABASE_URL in CI's unit job: a stand-in with the one field main() reads itself.
    monkeypatch.setattr(worker_mod, "get_settings", lambda: types.SimpleNamespace(replay_mode=False))
    monkeypatch.setattr(worker_mod, "make_parse", lambda settings: parse)

    def estimate(files, run_id):
        raise AssertionError("not called")

    monkeypatch.setattr(worker_mod, "make_estimate", lambda settings: estimate)
    monkeypatch.setattr(worker_mod, "make_publish", lambda settings: no_publish)
    engine = FakeEngine()
    monkeypatch.setattr("app.core.db.make_engine", lambda: engine)
    assert worker_mod.main(["--stale-after", "3", "--heartbeat", "1", "--idle", "0.5",
                            "--max-recoveries", "2", "--cleanup-every", "60",
                            "--orphan-max-age", "900"]) == 0
    sweep = seen.pop("cleanup")
    assert seen == {"parse": parse, "estimate": estimate, "publish": no_publish, "stale_after_s": 3.0,
                    "heartbeat_s": 1.0, "idle_s": 0.5, "max_recoveries": 2, "cleanup_interval_s": 60.0,
                    "replay": False}
    # The sweep uses the worker's own stale threshold, so it never removes a
    # container whose run this worker's claim would still consider held.
    assert sweep.func is worker_mod.container_cleanup.sweep and sweep.args == (engine,)
    assert sweep.keywords == {"stale_after": timedelta(seconds=3), "unknown_max_age": timedelta(seconds=900)}


def test_publisher_is_a_required_worker_argument():
    with pytest.raises(TypeError, match="publish"):
        Worker(engine=None, parse=parse_stub)  # type: ignore[call-arg]


@pytest.mark.parametrize("token", [None, "", "   "])
def test_no_github_token_starts_with_one_warning_and_the_not_configured_publisher(monkeypatch, caplog, token):
    settings = Settings(_env_file=None, database_url="postgresql://unused", llm_provider="fake",
                        github_token=token)
    assert worker_mod.make_publish(settings) is None
    seen = {}

    class FakeWorker:
        def __init__(self, engine, **kw):
            seen.update(kw)

        def run_forever(self, stop):
            pass

    class FakeEngine:
        def dispose(self):
            pass

    monkeypatch.setattr(worker_mod, "get_settings", lambda: settings)
    monkeypatch.setattr(worker_mod, "Worker", FakeWorker)
    monkeypatch.setattr("app.core.logging.configure_logging", lambda: None)
    monkeypatch.setattr("app.core.db.make_engine", lambda: FakeEngine())
    with caplog.at_level(logging.WARNING, logger="app.runs.worker"):
        assert worker_mod.main([]) == 0
    assert seen["publish"] is not_configured
    assert [r.getMessage() for r in caplog.records if "GITHUB_TOKEN" in r.getMessage()] == [
        'GITHUB_TOKEN not set: approved runs return to READY with "GitHub token not configured"']


def test_github_token_gives_the_real_publisher_without_exposing_it():
    settings = Settings(_env_file=None, database_url="postgresql://unused", github_token="github_pat_SECRETX")  # noqa: S106
    pub = worker_mod.make_publish(settings)
    assert isinstance(pub, GitHubPublisher)
    assert "SECRETX" not in repr(pub) and "SECRETX" not in repr(settings)


@pytest.mark.parametrize("key", [None, "", "   "])
def test_worker_refuses_to_start_with_gemini_and_no_key(monkeypatch, caplog, key):
    settings = Settings(_env_file=None, database_url="postgresql://unused", llm_provider="gemini",
                        llm_api_key=key)
    monkeypatch.setattr(worker_mod, "get_settings", lambda: settings)
    monkeypatch.setattr("app.core.logging.configure_logging", lambda: None)

    def no_engine():
        raise AssertionError("must refuse before connecting to the database")

    monkeypatch.setattr("app.core.db.make_engine", no_engine)
    with caplog.at_level(logging.ERROR, logger="app.runs.worker"):
        assert worker_mod.main([]) == 2
    assert "LLM_API_KEY" in caplog.text


def test_worker_starts_with_fake_provider_and_no_key():
    settings = Settings(_env_file=None, database_url="postgresql://unused", llm_provider="fake")
    parsed = worker_mod.make_parse(settings)("anything")
    assert parsed.spec == parse_stub("anything")
    assert (parsed.model, parsed.fallback) == ("fake", False)  # a demo is never mistaken for a real parse


# --- logging ----------------------------------------------------------------------------

def test_log_lines_are_json_with_run_context_and_drop_unknown_extras():
    rec = logging.LogRecord("app.runs.worker", logging.INFO, __file__, 1, "status %s", ("READY",), None)
    rec.run_id, rec.status, rec.database_url = RUN_ID, "READY", "postgresql://u:secret@h/db"
    line = json.loads(JsonFormatter().format(rec))
    assert line["run_id"] == RUN_ID and line["status"] == "READY" and line["msg"] == "status READY"
    assert "secret" not in json.dumps(line)


# --- replay mode --------------------------------------------------------------


def _replay_main(monkeypatch, settings):
    """Run worker.main with `settings`; returns (exit code, Worker kwargs or None)."""
    seen: dict = {}

    class FakeWorker:
        def __init__(self, engine, **kw):
            seen.update(kw)

        def run_forever(self, stop):
            pass

    class FakeEngine:
        def dispose(self):
            pass

    def real_service(*a, **k):
        raise AssertionError("a real LLM, Infracost or GitHub client was built in replay mode")

    monkeypatch.setattr(worker_mod, "Worker", FakeWorker)
    monkeypatch.setattr(worker_mod, "get_settings", lambda: settings)
    for name in ("make_parse", "make_estimate", "make_publish"):
        monkeypatch.setattr(worker_mod, name, real_service)
    monkeypatch.setattr("app.core.db.make_engine", lambda: FakeEngine())
    monkeypatch.setattr("app.core.logging.configure_logging", lambda: None)  # keep caplog's handler
    return worker_mod.main([]), (seen or None)


def test_replay_mode_wires_only_recorded_and_fake_services(monkeypatch):
    from app.integrations import replay

    settings = Settings(_env_file=None, database_url="postgresql://unused", replay_mode=True,
                        llm_provider="gemini", llm_api_key="would-be-real", infracost_api_key="ico-unused")
    code, kw = _replay_main(monkeypatch, settings)
    assert code == 0 and kw is not None
    assert kw["replay"] is True
    assert kw["estimate"] is replay.replay_estimate and kw["publish"] is replay.replay_publish
    assert kw["parse"]("anything").model == replay.REPLAY_MODEL


@pytest.mark.parametrize("token", ["ghp_realish", "  x  "])
def test_replay_mode_refuses_to_start_with_a_github_token(monkeypatch, caplog, token):
    settings = Settings(_env_file=None, database_url="postgresql://unused", replay_mode=True,
                        github_token=token)
    with caplog.at_level(logging.ERROR, logger="app.runs.worker"):
        code, kw = _replay_main(monkeypatch, settings)
    assert code == 2 and kw is None  # no worker was built
    assert "GITHUB_TOKEN" in caplog.text and token.strip() not in caplog.text


@pytest.mark.parametrize("token", [None, "", "   "])
def test_replay_mode_starts_without_a_token(monkeypatch, token):
    settings = Settings(_env_file=None, database_url="postgresql://unused", replay_mode=True,
                        github_token=token)
    assert _replay_main(monkeypatch, settings)[0] == 0

